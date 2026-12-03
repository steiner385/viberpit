package com.viberpit.android.voice

import com.viberpit.android.push.ActionRequest
import com.viberpit.android.push.PushPayload
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class VoicePolicyTest {
    private val origin = "https://vp.example"
    private val policy = VoicePolicy(origin)

    private fun perm(dangerous: Boolean, permId: String? = "p1", sessionId: String? = "s1") =
        PushPayload(PushPayload.PERMISSION_NEEDED, "T", "B", "/s/s1", "perm:p1", sessionId, permId, "Bash", dangerous, null, null, false)

    private fun input(handBack: Boolean = true, tag: String = "input:s1") =
        PushPayload(PushPayload.NEEDS_INPUT, "T", "B", "/s/s1", tag, "s1", null, null, false, null, null, handBack)

    private val decision =
        PushPayload(PushPayload.DECISION_NEEDED, "T", "B", "/d", "decision:product:x", null, null, null, false, null, "x", false)

    private val approve = ActionRequest.approve(origin, "s1", "p1", "perm:p1", "/s/s1")
    private val deny = ActionRequest.deny(origin, "s1", "p1", "perm:p1", "/s/s1")

    @Test fun dropForgetsADictatedReply() {
        val item = input()
        policy.decide(item, VoiceCommand.Reply("use main"), false)
        policy.drop()
        assertEquals(VoiceDecision.AskAgain, policy.decide(item, VoiceCommand.Send, false))
    }

    @Test fun dangerousLockedApproveIsRefused() {
        assertEquals(VoiceDecision.Refuse("That one needs you to unlock."), policy.decide(perm(true), VoiceCommand.Approve, locked = true))
    }

    @Test fun dangerousLockedDenyIsAllowed() {
        assertEquals(VoiceDecision.Act(deny), policy.decide(perm(true), VoiceCommand.Deny, locked = true))
    }

    @Test fun dangerousUnlockedApproveActs() {
        assertEquals(VoiceDecision.Act(approve), policy.decide(perm(true), VoiceCommand.Approve, locked = false))
    }

    @Test fun nonDangerousApproveActsEvenLocked() {
        assertEquals(VoiceDecision.Act(approve), policy.decide(perm(false), VoiceCommand.Approve, locked = true))
    }

    @Test fun approveNeedsBothIds() {
        assertEquals(VoiceDecision.AskAgain, policy.decide(perm(false, permId = null), VoiceCommand.Approve, false))
        assertEquals(VoiceDecision.AskAgain, policy.decide(perm(false, sessionId = null), VoiceCommand.Deny, false))
    }

    @Test fun approveOnNeedsInputAsksAgain() {
        assertEquals(VoiceDecision.AskAgain, policy.decide(input(), VoiceCommand.Approve, false))
        assertEquals(VoiceDecision.AskAgain, policy.decide(input(), VoiceCommand.Deny, false))
        assertEquals(VoiceDecision.AskAgain, policy.decide(decision, VoiceCommand.Approve, false))
    }

    @Test fun replyConfirmsFirstAndOnlySendActs() {
        val item = input()
        assertEquals(VoiceDecision.ConfirmReply("use main"), policy.decide(item, VoiceCommand.Reply("use main"), false))
        assertEquals(
            VoiceDecision.Act(ActionRequest.reply(origin, "s1", "use main", "input:s1", "/s/s1")),
            policy.decide(item, VoiceCommand.Send, false),
        )
    }

    @Test fun replyNeverActsWithoutSend() {
        val item = input()
        val results = listOf(
            policy.decide(item, VoiceCommand.Reply("x"), false),
            policy.decide(item, VoiceCommand.Repeat, false),
            policy.decide(item, VoiceCommand.Unknown, false),
        )
        assertFalse(results.any { it is VoiceDecision.Act })
    }

    @Test fun sendAfterASameTagRefreshAsksAgainAndDropsTheReply() {
        val a = input(tag = "session:s1:needs")
        val b = input(tag = "session:s1:needs") // the refreshed question: same tag, new instance
        assertEquals(VoiceDecision.ConfirmReply("X"), policy.decide(a, VoiceCommand.Reply("X"), false))
        assertEquals(VoiceDecision.AskAgain, policy.decide(b, VoiceCommand.Send, false))
        // dropped, not merely refused: sending against the original item no longer works either
        assertEquals(VoiceDecision.AskAgain, policy.decide(a, VoiceCommand.Send, false))
    }

    @Test fun permissionWithoutDangerousFieldIsRefusedWhenLocked() {
        val item = PushPayload.parse("""{"kind":"permission_needed","tag":"perm:p1","sessionId":"s1","permId":"p1"}""")!!
        assertEquals(VoiceDecision.Refuse("That one needs you to unlock."), policy.decide(item, VoiceCommand.Approve, locked = true))
        assertTrue(policy.decide(item, VoiceCommand.Deny, locked = true) is VoiceDecision.Act)
    }

    @Test fun sendWithoutPendingReplyAsksAgain() {
        assertEquals(VoiceDecision.AskAgain, policy.decide(input(), VoiceCommand.Send, false))
    }

    @Test fun sendIsSingleUse() {
        val item = input()
        policy.decide(item, VoiceCommand.Reply("x"), false)
        assertTrue(policy.decide(item, VoiceCommand.Send, false) is VoiceDecision.Act)
        assertEquals(VoiceDecision.AskAgain, policy.decide(item, VoiceCommand.Send, false))
    }

    @Test fun cancelDropsThePendingReply() {
        val item = input()
        policy.decide(item, VoiceCommand.Reply("x"), false)
        assertEquals(VoiceDecision.AskAgain, policy.decide(item, VoiceCommand.Cancel, false))
        assertEquals(VoiceDecision.AskAgain, policy.decide(item, VoiceCommand.Send, false))
    }

    @Test fun anyOtherCommandDropsThePendingReply() {
        val item = input()
        policy.decide(item, VoiceCommand.Reply("x"), false)
        assertEquals(VoiceDecision.Next, policy.decide(item, VoiceCommand.Skip, false))
        assertEquals(VoiceDecision.AskAgain, policy.decide(item, VoiceCommand.Send, false))
    }

    @Test fun pendingReplyIsBoundToItsItem() {
        policy.decide(input(tag = "input:s1"), VoiceCommand.Reply("x"), false)
        assertEquals(VoiceDecision.AskAgain, policy.decide(input(tag = "input:s2"), VoiceCommand.Send, false))
    }

    @Test fun newReplyReplacesThePendingOne() {
        val item = input()
        policy.decide(item, VoiceCommand.Reply("one"), false)
        policy.decide(item, VoiceCommand.Reply("two"), false)
        val act = policy.decide(item, VoiceCommand.Send, false) as VoiceDecision.Act
        assertEquals("two", act.request.text)
    }

    @Test fun replyNeedsCanReply() {
        assertEquals(VoiceDecision.AskAgain, policy.decide(input(handBack = false), VoiceCommand.Reply("x"), false))
        assertEquals(VoiceDecision.AskAgain, policy.decide(perm(false), VoiceCommand.Reply("x"), false))
        assertEquals(VoiceDecision.AskAgain, policy.decide(decision, VoiceCommand.Reply("x"), false))
    }

    @Test fun blankReplyAsksAgain() {
        assertEquals(VoiceDecision.AskAgain, policy.decide(input(), VoiceCommand.Reply("  "), false))
    }

    @Test fun itemWithoutTagCannotAct() {
        val noTag = PushPayload(PushPayload.PERMISSION_NEEDED, "T", "B", null, null, "s1", "p1", null, false, null, null, false)
        assertEquals(VoiceDecision.AskAgain, policy.decide(noTag, VoiceCommand.Approve, false))
    }

    @Test fun navigationCommands() {
        assertEquals(VoiceDecision.Next, policy.decide(perm(false), VoiceCommand.Skip, false))
        assertEquals(VoiceDecision.StopLoop, policy.decide(perm(false), VoiceCommand.Stop, false))
        assertEquals(VoiceDecision.AskAgain, policy.decide(perm(false), VoiceCommand.Repeat, false))
        assertEquals(VoiceDecision.AskAgain, policy.decide(perm(false), VoiceCommand.Unknown, false))
        assertEquals(VoiceDecision.AskAgain, policy.decide(perm(false), VoiceCommand.Cancel, false))
    }

    @Test fun refuseCopyDoesNotLeakIntoToString() {
        assertFalse(VoiceDecision.ConfirmReply("secret").toString().contains("secret"))
    }
}
