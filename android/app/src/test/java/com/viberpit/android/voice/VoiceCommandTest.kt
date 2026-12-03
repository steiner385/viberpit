package com.viberpit.android.voice

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Test

class VoiceCommandTest {
    private fun p(s: String) = VoiceCommand.parse(s)

    @Test fun exactPhrasesParse() {
        listOf("approve", "allow", "approve it", "allow it").forEach { assertEquals(it, VoiceCommand.Approve, p(it)) }
        listOf("deny", "reject", "block", "deny it").forEach { assertEquals(it, VoiceCommand.Deny, p(it)) }
        listOf("skip", "later", "next").forEach { assertEquals(it, VoiceCommand.Skip, p(it)) }
        listOf("repeat", "say again", "again").forEach { assertEquals(it, VoiceCommand.Repeat, p(it)) }
        listOf("send", "send it").forEach { assertEquals(it, VoiceCommand.Send, p(it)) }
        assertEquals(VoiceCommand.Cancel, p("cancel"))
        listOf("stop listening", "voice off").forEach { assertEquals(it, VoiceCommand.Stop, p(it)) }
    }

    @Test fun caseWhitespaceAndPunctuationAreNormalised() {
        assertEquals(VoiceCommand.Approve, p("  Approve. "))
        assertEquals(VoiceCommand.Deny, p("DENY IT!"))
        assertEquals(VoiceCommand.Approve, p("approve, it"))
    }

    @Test fun negationNeverApproves() {
        listOf(
            "don't approve", "dont approve", "do not approve", "do not allow it", "never approve",
            "no approve", "approve not", "not approve", "don’t approve", "deny, don't approve", "no deny",
            "can't approve", "wouldn't approve",
        ).forEach { assertEquals(it, VoiceCommand.Unknown, p(it)) }
    }

    @Test fun questionsAndHedgesAreUnknown() {
        listOf("approve?", "approve it?", "deny?", "should I approve", "maybe approve", "approve maybe", "approve and deny")
            .forEach { assertEquals(it, VoiceCommand.Unknown, p(it)) }
    }

    @Test fun everyQuestionMarkFormIsUnknown() {
        listOf("approve？", "approve‽", "approve⁇", "approve¿", "approve⸮", "¿approve", "approve ？", "deny？")
            .forEach { assertEquals(it, VoiceCommand.Unknown, p(it)) }
    }

    @Test fun arabicAndGreekQuestionMarksAreUnknown() {
        assertEquals(VoiceCommand.Unknown, p("approve\u061F"))
        assertEquals(VoiceCommand.Unknown, p("approve\u037E"))
        assertEquals(VoiceCommand.Unknown, p("deny \u037E"))
    }

    @Test fun replyMayStillContainFullWidthQuestion() {
        assertEquals(VoiceCommand.Reply("ready？"), p("reply ready？"))
    }

    @Test fun bareAssentIsUnknown() {
        listOf("yes", "okay", "ok", "sure", "yeah", "go ahead", "", "   ", "...").forEach { assertEquals(it, VoiceCommand.Unknown, p(it)) }
    }

    @Test fun replyKeepsOriginalCasing() {
        assertEquals(VoiceCommand.Reply("use the main branch"), p("Reply use the main branch"))
        assertEquals(VoiceCommand.Reply("Use Postgres"), p("answer Use Postgres"))
        assertEquals(VoiceCommand.Reply("Yes, go ahead"), p("Tell it Yes, go ahead"))
        assertEquals(VoiceCommand.Reply("use X"), p("  reply, use X  "))
    }

    @Test fun replyMayContainNegationAndQuestionMark() {
        assertEquals(VoiceCommand.Reply("don't touch the migrations"), p("reply don't touch the migrations"))
        assertEquals(VoiceCommand.Reply("is it ready?"), p("reply is it ready?"))
    }

    @Test fun replyNeedsText() {
        assertEquals(VoiceCommand.Unknown, p("reply"))
        assertEquals(VoiceCommand.Unknown, p("reply   "))
        assertEquals(VoiceCommand.Unknown, p("reply ."))
        assertEquals(VoiceCommand.Unknown, p("tell it"))
        assertEquals(VoiceCommand.Unknown, p("replying to you"))
        assertEquals(VoiceCommand.Unknown, p("answered"))
    }

    @Test fun replyIsOnlyAtTheStart() {
        assertEquals(VoiceCommand.Unknown, p("please reply use main"))
    }

    @Test fun toStringNeverIncludesReplyText() {
        assertFalse(VoiceCommand.Reply("secret password").toString().contains("secret"))
    }
}
