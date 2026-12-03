package com.viberpit.android.voice

import com.viberpit.android.push.ActionOutcome
import com.viberpit.android.push.ActionPerformer
import com.viberpit.android.push.ActionRequest
import com.viberpit.android.push.PushPayload
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.DelicateCoroutinesApi
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.newSingleThreadContext
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.receiveAsFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class, DelicateCoroutinesApi::class)
class VoiceLoopTest {
    private class FakeSpeaker : Speaker {
        val spoken = mutableListOf<String>()
        var stops = 0

        /** Called with each utterance; true makes it hang until [stop]. */
        var hangOn: (String) -> Boolean = { false }
        var throwOn: (String) -> Boolean = { false }

        /** Called with each utterance; true refuses it (returns false at once, as during a phone call). */
        var refuseOn: (String) -> Boolean = { false }
        val threads = mutableSetOf<String>()
        private var hanging: CompletableDeferred<Boolean>? = null

        override suspend fun speak(text: String): Boolean {
            spoken += text
            threads += threadName()
            if (throwOn(text)) throw IllegalStateException("engine died")
            if (refuseOn(text)) return false
            if (hangOn(text)) {
                val d = CompletableDeferred<Boolean>()
                hanging = d
                return d.await()
            }
            delay(1_000)
            return true
        }

        override fun stop() {
            stops++
            hanging?.complete(false)
            hanging = null
        }
    }

    private class FakeListener : Listener {
        /** One step per listen; with none left a listen hangs until [stop]. */
        val script = ArrayDeque<suspend () -> String?>()
        var listens = 0
        var stops = 0
        val threads = mutableSetOf<String>()
        private var hanging: CompletableDeferred<String?>? = null

        /** A recognizer that never works: every listen with no script left throws. */
        var broken = false

        fun say(vararg heard: String?) = heard.forEach { h ->
            script.addLast {
                delay(500)
                h
            }
        }

        override suspend fun listen(timeoutMs: Long): String? {
            listens++
            threads += threadName()
            script.removeFirstOrNull()?.let { return it() }
            if (broken) {
                delay(500)
                throw IllegalStateException("recognizer unavailable")
            }
            val d = CompletableDeferred<String?>()
            hanging = d
            return d.await()
        }

        override fun stop() {
            stops++
            hanging?.complete(null)
            hanging = null
        }
    }

    private class FakePerformer : ActionPerformer {
        val calls = mutableListOf<ActionRequest>()
        var outcome: (ActionRequest) -> ActionOutcome = {
            when (it.type) {
                ActionRequest.Type.Approve -> ActionOutcome.Approved
                ActionRequest.Type.Deny -> ActionOutcome.Denied
                ActionRequest.Type.Reply -> ActionOutcome.Sent
            }
        }
        var latencyMs = 200L

        override suspend fun perform(request: ActionRequest): ActionOutcome {
            calls += request
            delay(latencyMs)
            return outcome(request)
        }
    }

    private class Harness(scope: TestScope, dispatcher: CoroutineDispatcher = StandardTestDispatcher(scope.testScheduler)) {
        val frames = Channel<WatchFrame>(Channel.UNLIMITED)
        val speaker = FakeSpeaker()
        val listener = FakeListener()
        val performer = FakePerformer()
        val focusLost = MutableSharedFlow<Unit>(extraBufferCapacity = 8)
        var locked = false
        var end: VoiceLoop.End? = null
        val logged = mutableListOf<String>()
        val loop = VoiceLoop(
            frames = frames.receiveAsFlow(),
            speaker = speaker,
            listener = listener,
            lock = { locked },
            performer = performer,
            focus = object : FocusEvents {
                override val lost: Flow<Unit> = focusLost
            },
            origin = ORIGIN,
            clock = { scope.testScheduler.currentTime },
            dispatcher = dispatcher,
            log = { logged += it },
        )

        fun send(vararg f: WatchFrame) = f.forEach { frames.trySend(it) }

        fun attention(p: PushPayload) = send(WatchFrame.Attention(p))
    }

    private fun TestScope.start(): Harness {
        val h = Harness(this)
        backgroundScope.launch { h.end = h.loop.run() }
        runCurrent()
        return h
    }

    /** backgroundScope work is not driven by advanceUntilIdle: run a minute of virtual time instead. */
    private fun TestScope.settle() {
        advanceTimeBy(60_000)
        runCurrent()
    }

    private fun perm(dangerous: Boolean, id: String = "p1", session: String = "s1") = PushPayload(
        PushPayload.PERMISSION_NEEDED, "Bash", "Run ls", "/s/$session", "perm:$id", session, id, "Bash", dangerous, null, null, false,
    )

    private fun snapshot(vararg needsYou: String) = WatchFrame.Snapshot(
        needsYou.map { SessionPhase(it, "awaiting_input", Phase.NeedsYou) } + SessionPhase("w", "running", Phase.Working),
    )

    private fun input(tag: String = "input:s1", body: String = "Which branch?") = PushPayload(
        PushPayload.NEEDS_INPUT, "Session", body, "/s/s1", tag, "s1", null, null, false, null, null, true,
    )

    private fun clear(tag: String) =
        PushPayload(PushPayload.CLEAR, "ViberPit", "", null, tag, null, null, null, false, null, null, false)

    private val decision = PushPayload(
        PushPayload.DECISION_NEEDED, "Decide", "Ship the roadmap?", "/d", "decision:x", null, null, null, false, null, "x", false,
    )

    @Test fun lockFlippingBetweenAnnounceAndDecideRefusesTheDangerousApprove() = runTest {
        val h = start()
        h.listener.script.addLast {
            delay(500)
            h.locked = true // the phone locked while the user was answering
            "approve"
        }
        h.attention(perm(dangerous = true))
        settle()
        assertEquals(listOf(SpokenText.announce(perm(true), false), "That one needs you to unlock."), h.speaker.spoken)
        assertTrue(h.performer.calls.isEmpty())
    }

    @Test fun clearOfTheHeadDuringListenStopsAndSaysCleared() = runTest {
        val h = start()
        h.attention(perm(dangerous = false))
        advanceTimeBy(2_000) // announced, now listening (hangs)
        assertEquals(1, h.listener.listens)
        h.attention(clear("perm:p1"))
        settle()
        assertTrue(h.listener.stops >= 1)
        assertEquals(SpokenText.cleared, h.speaker.spoken.last())
        assertTrue(h.performer.calls.isEmpty())
    }

    @Test fun clearOfANonHeadItemSaysNothing() = runTest {
        val h = start()
        h.attention(perm(false, "p1"))
        h.attention(perm(false, "p2"))
        advanceTimeBy(2_000)
        h.attention(clear("perm:p2"))
        advanceTimeBy(100)
        assertFalse(SpokenText.cleared in h.speaker.spoken)
        assertEquals(0, h.listener.stops)
    }

    @Test fun theServersClearForOurOwnAnswerDoesNotInterruptTheOutcome() = runTest {
        val h = start()
        h.performer.latencyMs = 2_000
        h.listener.say("approve")
        h.attention(perm(false))
        advanceTimeBy(2_000) // announce + listen done, performing
        assertEquals(1, h.performer.calls.size)
        h.attention(clear("perm:p1"))
        settle()
        assertEquals("Approved", h.speaker.spoken.last())
        assertFalse(SpokenText.cleared in h.speaker.spoken)
    }

    @Test fun alreadyAnsweredIsSpoken() = runTest {
        val h = start()
        h.performer.outcome = { ActionOutcome.AlreadyAnswered }
        h.listener.say("deny")
        h.attention(perm(true))
        settle()
        assertEquals(listOf(ActionRequest.deny(ORIGIN, "s1", "p1", "perm:p1", "/s/s1")), h.performer.calls)
        assertEquals("Already answered", h.speaker.spoken.last())
    }

    @Test fun twoUnknownsSkipThenTheNextItem() = runTest {
        val h = start()
        h.listener.say("huh", null, "deny")
        h.attention(perm(false, "p1"))
        h.attention(perm(false, "p2"))
        settle()
        val a = SpokenText.announce(perm(false, "p1"), false)
        val b = SpokenText.announce(perm(false, "p2"), false)
        assertEquals(listOf(a, a, SpokenText.skipped, b, "Denied"), h.speaker.spoken)
        assertEquals(listOf(ActionRequest.deny(ORIGIN, "s1", "p2", "perm:p2", "/s/s1")), h.performer.calls)
    }

    @Test fun replyThenSendSendsOnceWithTheText() = runTest {
        val h = start()
        h.listener.say("reply use main", "send")
        h.attention(input())
        settle()
        assertEquals(listOf(ActionRequest.reply(ORIGIN, "s1", "use main", "input:s1", "/s/s1")), h.performer.calls)
        assertTrue(SpokenText.readBack("use main") in h.speaker.spoken)
        assertEquals("Sent", h.speaker.spoken.last())
    }

    @Test fun replyThenCancelSendsNothing() = runTest {
        val h = start()
        h.listener.say("reply use main", "cancel", null)
        h.attention(input())
        settle()
        assertTrue(h.performer.calls.isEmpty())
        assertEquals(SpokenText.skipped, h.speaker.spoken.last())
    }

    @Test fun anItemRefreshedWhileListeningIsAskedAfreshAndTheOldReplyIsDropped() = runTest {
        val h = start()
        h.listener.script.addLast {
            h.attention(input(body = "Which remote?")) // same tag, a new question
            delay(500)
            "reply use main"
        }
        h.listener.say("send")
        h.attention(input())
        settle()
        assertEquals(SpokenText.announce(input(body = "Which remote?"), false), h.speaker.spoken[1])
        // "send" without a read-back for the new item is not a send.
        assertTrue(h.performer.calls.isEmpty())
    }

    @Test fun focusLossMidAnnounceReannouncesTheSameItemAfterFocusReturns() = runTest {
        val h = start()
        val text = SpokenText.announce(perm(false), false)
        var first = true
        h.speaker.hangOn = { it == text && first.also { first = false } }
        h.listener.say("deny")
        h.attention(perm(false))
        advanceTimeBy(500)
        h.focusLost.tryEmit(Unit)
        runCurrent()
        assertTrue(h.speaker.stops >= 1)
        assertEquals(0, h.listener.listens)
        settle()
        assertEquals(listOf(text, text, "Denied"), h.speaker.spoken)
        assertEquals(1, h.performer.calls.size)
    }

    @Test fun aDecisionItemIsAnnouncedWithoutListening() = runTest {
        val h = start()
        h.attention(decision)
        settle()
        assertEquals(listOf(SpokenText.announce(decision, false)), h.speaker.spoken)
        assertEquals(0, h.listener.listens)
    }

    @Test fun theSnapshotCountIsSpokenOnce() = runTest {
        val h = start()
        val snap = WatchFrame.Snapshot(
            listOf(
                SessionPhase("s1", "awaiting_input", Phase.NeedsYou),
                SessionPhase("s2", "running", Phase.Working),
            ),
        )
        h.send(WatchFrame.Connected, snap)
        settle()
        h.send(WatchFrame.Reconnecting(1), WatchFrame.Connected, snap)
        settle()
        assertEquals(listOf(SpokenText.started(1)), h.speaker.spoken)
    }

    @Test fun stopEndsRun() = runTest {
        val h = start()
        h.listener.say("voice off")
        h.attention(perm(false))
        settle()
        assertEquals(VoiceLoop.End.Stopped, h.end)
        assertTrue(h.performer.calls.isEmpty())
    }

    @Test fun signedOutEndsRunAndStopsTheAdapters() = runTest {
        val h = start()
        h.attention(perm(false))
        advanceTimeBy(2_000) // listening
        h.send(WatchFrame.SignedOut)
        settle()
        assertEquals(VoiceLoop.End.SignedOut, h.end)
        assertTrue(h.listener.stops >= 1)
    }

    @Test fun pushToTalkRepliesToTheLastSpokenItem() = runTest {
        val h = start()
        h.listener.say(null, null) // ignored twice: skipped
        h.attention(input())
        settle()
        assertEquals(SpokenText.skipped, h.speaker.spoken.last())
        val before = h.speaker.spoken.size
        h.listener.say("reply use main", "send")
        h.loop.pushToTalk()
        settle()
        // No re-announcement: push-to-talk listens straight away.
        assertEquals(listOf(SpokenText.readBack("use main"), "Sent"), h.speaker.spoken.drop(before))
        assertEquals(listOf(ActionRequest.reply(ORIGIN, "s1", "use main", "input:s1", "/s/s1")), h.performer.calls)
    }

    @Test fun pushToTalkDoesNotApprove() = runTest {
        val h = start()
        h.listener.say(null, null)
        h.attention(perm(false))
        settle()
        h.listener.say("approve")
        h.loop.pushToTalk()
        settle()
        assertTrue(h.performer.calls.isEmpty())
    }

    @Test fun pushToTalkWithNothingSpokenDoesNotListen() = runTest {
        val h = start()
        h.loop.pushToTalk()
        settle()
        assertEquals(0, h.listener.listens)
        assertNull(h.end)
    }

    @Test fun theLoopRunsConfinedToItsDispatcherWhoeverCallsRun() = runBlocking {
        val loopThread = newSingleThreadContext("vp-loop")
        try {
            val frames = Channel<WatchFrame>(Channel.UNLIMITED)
            val speaker = FakeSpeaker()
            val listener = FakeListener().apply { say("deny") }
            val lockThreads = mutableSetOf<String>()
            val performed = CompletableDeferred<String>()
            val loop = VoiceLoop(
                frames = frames.receiveAsFlow(),
                speaker = speaker,
                listener = listener,
                lock = {
                    synchronized(lockThreads) { lockThreads += threadName() }
                    false
                },
                performer = {
                    performed.complete(threadName())
                    ActionOutcome.Denied
                },
                focus = object : FocusEvents {
                    override val lost: Flow<Unit> = MutableSharedFlow()
                },
                origin = ORIGIN,
                dispatcher = loopThread,
            )
            val job = launch(Dispatchers.IO) { loop.run() } // e.g. a service scope
            frames.send(WatchFrame.Attention(perm(false)))
            val performer = withTimeout(10_000) { performed.await() }
            job.cancelAndJoin()
            assertEquals("vp-loop", performer)
            assertEquals(setOf("vp-loop"), lockThreads)
            assertEquals(setOf("vp-loop"), speaker.threads)
            assertEquals(setOf("vp-loop"), listener.threads)
        } finally {
            loopThread.close()
        }
    }

    @Test fun anOutcomeThatFailsToSpeakDoesNotReaskTheAnsweredItem() = runTest {
        val h = start()
        h.speaker.throwOn = { it == "Denied" }
        h.listener.say("deny", "deny")
        h.attention(perm(false))
        settle()
        assertEquals(1, h.performer.calls.size)
        assertEquals(1, h.speaker.spoken.count { it == SpokenText.announce(perm(false), false) })
    }

    @Test fun aFocusLossDuringTheTrailingSkipDoesNotReask() = runTest {
        val h = start()
        h.speaker.hangOn = { it == SpokenText.skipped }
        h.listener.say("skip", "deny")
        h.attention(perm(false))
        advanceTimeBy(2_000) // announced, heard "skip", now saying "skipped"
        h.focusLost.tryEmit(Unit)
        settle()
        assertEquals(1, h.speaker.spoken.count { it == SpokenText.announce(perm(false), false) })
        assertTrue(h.performer.calls.isEmpty())
    }

    @Test fun aFocusLossDuringTheRefusalDoesNotReask() = runTest {
        val h = start()
        h.locked = true
        h.speaker.hangOn = { it == "That one needs you to unlock." }
        h.listener.say("approve", "deny")
        h.attention(perm(true))
        advanceTimeBy(2_000)
        h.focusLost.tryEmit(Unit)
        settle()
        assertEquals(1, h.speaker.spoken.count { it == SpokenText.announce(perm(true), true) })
        assertTrue(h.performer.calls.isEmpty())
    }

    @Test fun anItemClearedWhileItsAnswerIsInFlightIsNotPushToTalkTarget() = runTest {
        val h = start()
        h.performer.latencyMs = 2_000
        h.performer.outcome = { ActionOutcome.Unreachable }
        h.listener.say("deny")
        h.attention(perm(false))
        advanceTimeBy(2_000) // performing
        h.attention(clear("perm:p1"))
        settle()
        val listens = h.listener.listens
        h.listener.say("reply hello")
        h.loop.pushToTalk()
        settle()
        assertEquals(listens, h.listener.listens)
    }

    @Test fun pushToTalkIgnoresAStaleLastItem() = runTest {
        val h = start()
        h.listener.say(null, null)
        h.attention(input())
        settle()
        advanceTimeBy(11L * 60 * 1000)
        val listens = h.listener.listens
        h.listener.say("reply use main", "send")
        h.loop.pushToTalk()
        settle()
        assertEquals(listens, h.listener.listens)
        assertTrue(h.performer.calls.isEmpty())
    }

    @Test fun aReplyDictatedBeforeAFocusLossIsNotSentByALaterSend() = runTest {
        val h = start()
        var first = true
        h.speaker.hangOn = { it == SpokenText.readBack("use main") && first.also { first = false } }
        h.listener.say("reply use main", "send", null)
        h.attention(input())
        advanceTimeBy(2_000) // reading back
        h.focusLost.tryEmit(Unit)
        settle()
        assertTrue(h.performer.calls.isEmpty())
        assertEquals(SpokenText.skipped, h.speaker.spoken.last())
    }

    // --- Bounded retries (a recognizer or audio path that never works must not loop forever) ---

    @Test fun aListenerThatAlwaysFailsAnnouncesAnItemTwiceThenSkipsIt() = runTest {
        val h = start()
        h.listener.broken = true
        h.attention(perm(false))
        settle()
        settle()
        val a = SpokenText.announce(perm(false), false)
        assertEquals(listOf(a, a, SpokenText.skipped), h.speaker.spoken)
        assertNull(h.end)
        // Content-free: the cause's class name only.
        assertEquals(2, h.logged.size)
        assertTrue(h.logged.all { "IllegalStateException" in it })
        assertFalse(h.logged.any { "Run ls" in it || "recognizer unavailable" in it })
    }

    @Test fun repeatedFocusLossAfterTheAnnouncementAlsoSettlesTheItem() = runTest {
        val h = start()
        val a = SpokenText.announce(perm(false), false)
        h.attention(perm(false))
        repeat(3) {
            advanceTimeBy(1_500) // announced, now listening (hangs)
            h.focusLost.tryEmit(Unit)
            runCurrent()
            advanceTimeBy(3_000)
        }
        settle()
        assertEquals(listOf(a, a, SpokenText.skipped), h.speaker.spoken)
        assertTrue(h.logged.all { it.endsWith("focus loss") })
    }

    @Test fun aRefusedAnnouncementCostsNothing() = runTest {
        val h = start()
        val a = SpokenText.announce(perm(false), false)
        var refusals = 5
        h.speaker.refuseOn = { it == a && refusals-- > 0 } // a phone call: focus refused
        h.listener.script.addLast { throw IllegalStateException("one hiccup") }
        h.listener.say("deny")
        h.attention(perm(false))
        settle()
        assertEquals(listOf(ActionRequest.deny(ORIGIN, "s1", "p1", "perm:p1", "/s/s1")), h.performer.calls)
        assertFalse(SpokenText.skipped in h.speaker.spoken)
    }

    @Test fun anItemRequeuedForeverStillExpires() = runTest {
        val h = start()
        h.speaker.refuseOn = { true }
        h.attention(perm(false))
        advanceTimeBy(11L * 60 * 1000)
        runCurrent()
        val tries = h.speaker.spoken.size
        assertTrue(tries > 10)
        settle()
        assertEquals(tries, h.speaker.spoken.size)
    }

    @Test fun threeItemsInARowSettledByFailuresEndTheRun() = runTest {
        val h = start()
        h.listener.broken = true
        h.attention(perm(false, "p1"))
        h.attention(perm(false, "p2"))
        h.attention(perm(false, "p3"))
        h.attention(perm(false, "p4"))
        settle()
        settle()
        assertEquals(VoiceLoop.End.RecognitionFailing, h.end)
        assertEquals(2, h.speaker.spoken.count { it == SpokenText.skipped })
        // p1..p3 twice each; p4 never (every perm item reads the same text, so count them).
        assertEquals(6, h.speaker.spoken.count { it == SpokenText.announce(perm(false, "p4"), false) })
    }

    @Test fun anAnsweredItemResetsTheConsecutiveFailureCount() = runTest {
        val h = start()
        h.listener.broken = true
        h.attention(perm(false, "p1"))
        h.attention(perm(false, "p2"))
        settle()
        settle()
        h.attention(decision) // no listen: finishes normally
        settle()
        h.attention(perm(false, "p3"))
        settle()
        settle()
        assertNull(h.end)
    }

    // --- Reconnects ---

    @Test fun aReconnectWithANewWaitingSessionSaysSoOnce() = runTest {
        val h = start()
        h.send(WatchFrame.Connected, snapshot("s1"))
        settle()
        h.send(WatchFrame.Reconnecting(1), WatchFrame.Connected, snapshot("s1", "s2"))
        settle()
        h.send(WatchFrame.Reconnecting(1), WatchFrame.Connected, snapshot("s1", "s2"))
        settle()
        assertEquals(listOf(SpokenText.started(1), SpokenText.moreWaiting(1)), h.speaker.spoken)
        h.send(WatchFrame.Reconnecting(1), WatchFrame.Connected, snapshot("s1", "s2", "s3", "s4"))
        settle()
        assertEquals(SpokenText.moreWaiting(2), h.speaker.spoken.last())
    }

    @Test fun aReconnectSaysNothingForASessionAlreadyQueued() = runTest {
        val h = start()
        h.send(WatchFrame.Connected, snapshot("s1"))
        settle()
        h.attention(perm(false, "p2", session = "s2"))
        advanceTimeBy(2_000) // announced, listening (hangs): the item is current
        h.send(WatchFrame.Reconnecting(1), WatchFrame.Connected, snapshot("s1", "s2"))
        settle()
        assertFalse(h.speaker.spoken.any { it == SpokenText.moreWaiting(1) })
    }

    // --- The headset button's target ---

    @Test fun hasTargetIsTheItemBeingHandledOrTheLastOneReadOut() = runTest {
        val h = start()
        assertFalse(h.loop.hasTarget())
        h.listener.say(null, null)
        h.attention(input())
        advanceTimeBy(1_500)
        assertTrue(h.loop.hasTarget()) // being handled
        settle()
        assertTrue(h.loop.hasTarget()) // skipped: push-to-talk can still reply
        advanceTimeBy(11L * 60 * 1000)
        assertFalse(h.loop.hasTarget()) // too old
    }

    @Test fun hasTargetIsFalseOnceTheLastItemWasAnswered() = runTest {
        val h = start()
        h.listener.say("deny")
        h.attention(perm(false))
        settle()
        assertFalse(h.loop.hasTarget())
    }

    private companion object {
        /** Coroutine debug mode suffixes " @coroutine#N" to thread names. */
        fun threadName(): String = Thread.currentThread().name.substringBefore(" @")

        const val ORIGIN = "https://vp.example"
    }
}
