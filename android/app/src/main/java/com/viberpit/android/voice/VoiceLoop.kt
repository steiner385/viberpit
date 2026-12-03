package com.viberpit.android.voice

import android.util.Log
import com.viberpit.android.push.ActionOutcome
import com.viberpit.android.push.ActionPerformer
import com.viberpit.android.push.PushPayload
import com.viberpit.android.push.performCapped
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.cancelChildren
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.util.concurrent.atomic.AtomicBoolean

/**
 * The hands-free loop: reads out what needs the user, one item at a time, and acts on the answer.
 *
 * For each item: announce → listen → [VoicePolicy.decide] (with the lock state read right then,
 * never at announce time) → act through [performer] → speak the outcome. An unclear answer is
 * asked once more, then the item is skipped. A clear frame for the item being handled stops both
 * adapters and says so; a focus loss stops them and retries the same item [focusRetryMs] later.
 *
 * Retries are bounded: an item interrupted [MAX_INTERRUPTIONS] times after it was read out in full
 * (focus loss, a failed utterance, an adapter exception) is skipped, and [MAX_SETTLED_IN_A_ROW]
 * items in a row skipped that way end [run] with [End.RecognitionFailing]. A refused announcement
 * (focus refused, e.g. during a phone call) costs nothing. Only the cause is logged, via [log].
 *
 * Confinement: [run] executes entirely on `dispatcher.limitedParallelism(1)` whatever scope calls
 * it, so frame handling, focus losses, push-to-talk and the item being handled never interleave
 * except at suspension points (the identity check → decide → commit sequence has none). Pass a
 * single-threaded dispatcher (default: main) to also pin it to one thread.
 *
 * Single-use: [run] once. Nothing heard or spoken is logged.
 */
class VoiceLoop(
    private val frames: Flow<WatchFrame>,
    private val speaker: Speaker,
    private val listener: Listener,
    private val lock: LockState,
    private val performer: ActionPerformer,
    private val focus: FocusEvents,
    origin: String,
    private val clock: () -> Long = System::currentTimeMillis,
    private val focusRetryMs: Long = FOCUS_RETRY_MS,
    dispatcher: CoroutineDispatcher = Dispatchers.Main.immediate,
    private val log: (String) -> Unit = { Log.i(TAG, it) },
) {
    private val confined = dispatcher.limitedParallelism(1)

    /** Why [run] returned. */
    enum class End {
        /** The user said "stop listening" / "voice off". */
        Stopped,

        /** The device token is gone: the watch said [WatchFrame.SignedOut]. */
        SignedOut,

        /** The watch flow completed without signing out (an origin it would not connect to). */
        FramesEnded,

        /** Several items in a row could not be heard out: recognition (or the audio path) is not working here. */
        RecognitionFailing,
    }

    private sealed interface Event {
        class Frame(val frame: WatchFrame) : Event
        data object FramesEnded : Event
        data object FocusLost : Event
        data object PushToTalk : Event
        class Resume(val generation: Int) : Event
        class Done(val work: Work, val result: Result) : Event
    }

    private sealed interface Work {
        class Notice(val text: String) : Work

        /** [talk]: started by push-to-talk, so the first listen comes without an announcement. */
        class Item(val item: PushPayload, val talk: Boolean) : Work {
            /** Set once a prompt for it was spoken in full (push-to-talk: it was read out before). */
            @Volatile var announced = talk

            /** Set once the answer is on its way: a clear or focus loss no longer cancels it. */
            @Volatile var committed = false

            /** Set once the user's answer settled the item (acted, refused, skipped): it is never asked again. */
            @Volatile var decided = false
        }
    }

    private sealed interface Result {
        /** [item]: the instance it ended on (null when it was cleared); [answered]: the server took an answer. */
        class Finished(val item: PushPayload?, val answered: Boolean) : Result
        /** [cause] is content-free: "focus loss", "speak returned false" or an exception's class name. */
        class Interrupted(val cause: String) : Result
        data object Stop : Result
    }

    private val queue = AttentionQueue(clock)
    private val policy = VoicePolicy(origin)
    private val events = Channel<Event>(Channel.UNLIMITED)
    private val used = AtomicBoolean(false)

    /** The item last read out and still unanswered, for push-to-talk; written on the loop, read by [hasTarget]. */
    @Volatile private var last: PushPayload? = null
    @Volatile private var lastAt = 0L

    /**
     * Whether push-to-talk has something to talk back to: an item being handled, or one read out
     * and still unanswered. Safe from any thread (the headset callback asks it on main).
     */
    fun hasTarget(): Boolean {
        if (queue.current != null) return true
        val at = lastAt
        return last != null && clock() - at <= AttentionQueue.MAX_AGE_MS
    }

    /** The headset button: listen once for Repeat, Skip or Reply (or Stop) about the last item read out. */
    fun pushToTalk() {
        events.trySend(Event.PushToTalk)
    }

    suspend fun run(): End {
        check(used.compareAndSet(false, true)) { "VoiceLoop.run() is single-use" }
        return withContext(confined) { loopScope() }
    }

    private suspend fun loopScope(): End {
        return coroutineScope {
            launch {
                frames.collect { events.send(Event.Frame(it)) }
                events.send(Event.FramesEnded)
            }
            launch { focus.lost.collect { events.send(Event.FocusLost) } }
            try {
                Session(this).loop()
            } finally {
                speaker.stop()
                listener.stop()
                coroutineContext.cancelChildren()
            }
        }
    }

    /** The loop's state; touched only from [loop]'s coroutine. */
    private inner class Session(private val scope: CoroutineScope) {
        private inner class Running(val work: Work, val job: Job)

        private var running: Running? = null
        private val notices = ArrayDeque<String>()
        private var greeted = false
        private var talkWanted = false
        private var paused = false
        private var pauseGeneration = 0

        /** Counted interruptions per item tag (see [interrupted]). */
        private val interruptions = HashMap<String, Int>()
        private var settledInARow = 0

        /** The NeedsYou sessions of the last snapshot; null before the first. */
        private var needsYou: Set<String>? = null

        suspend fun loop(): End {
            while (true) {
                if (running == null && !paused) startNext()
                when (val e = events.receive()) {
                    is Event.Frame -> when (val f = e.frame) {
                            is WatchFrame.Snapshot -> snapshot(f)
                        is WatchFrame.Attention -> attention(f.payload)
                        WatchFrame.SignedOut -> return End.SignedOut
                        // Status / Connected / Reconnecting are for the service's own UI.
                        else -> Unit
                    }
                    Event.FramesEnded -> return End.FramesEnded
                    Event.FocusLost -> if (focusLost()) return End.RecognitionFailing
                    Event.PushToTalk -> if (running?.work !is Work.Item) talkWanted = true
                    is Event.Resume -> if (e.generation == pauseGeneration) paused = false
                    is Event.Done -> if (running?.work === e.work) {
                        running = null
                        finished(e.work, e.result)?.let { return it }
                    }
                }
            }
        }

        /**
         * The first snapshot is greeted with its count. A later one (a reconnect) names, once, the
         * sessions that started waiting meanwhile with nothing queued for them: their cards were
         * sent while the watch was down.
         */
        private fun snapshot(f: WatchFrame.Snapshot) {
            val now = f.sessions.filter { it.phase == Phase.NeedsYou }.map { it.sessionId }.toSet()
            val before = needsYou
            needsYou = now
            if (!greeted) {
                greeted = true
                notices.addLast(SpokenText.started(now.size))
                return
            }
            val missed = (now - (before ?: emptySet())).count { !queue.hasSession(it) }
            if (missed > 0) notices.addLast(SpokenText.moreWaiting(missed))
        }

        private suspend fun attention(payload: PushPayload) {
            val tag = payload.tag ?: return
            if (last?.tag == tag) last = null
            if (!payload.isClear) {
                queue.offer(payload)
                return
            }
            interruptions.remove(tag)
            val head = queue.clear(tag)
            val r = running ?: return
            val w = r.work
            // Our own answer's clear arrives while the outcome is on its way: let it finish.
            if (head && w is Work.Item && w.item.tag == tag && !w.committed) {
                interrupt(r)
                notices.addFirst(SpokenText.cleared)
            }
        }

        /** True when the loop should end. */
        private suspend fun focusLost(): Boolean {
            val r = running ?: return false
            val w = r.work
            if (w is Work.Item && (w.committed || w.decided)) {
                speaker.stop() // the trailing outcome / skip / refusal is cut short; the decision stands
                return false
            }
            interrupt(r)
            if (w is Work.Item) return interrupted(w, "focus loss")
            pause()
            return false
        }

        /**
         * [work] was cut short before the user decided. Retried after a pause, unless it was
         * already interrupted [MAX_INTERRUPTIONS] times after being read out in full: then it is
         * settled as skipped (it is still in the app). True when too many items in a row went that
         * way and the loop should end.
         */
        private fun interrupted(work: Work.Item, cause: String): Boolean {
            log("voice item interrupted: $cause")
            pause()
            val current = queue.current ?: return false
            val tag = current.tag ?: return false
            val count = (interruptions[tag] ?: 0) + if (work.announced) 1 else 0
            if (count < MAX_INTERRUPTIONS) {
                interruptions[tag] = count
                queue.requeueFront(current)
                return false
            }
            interruptions.remove(tag)
            lastAt = clock()
            last = current
            if (++settledInARow >= MAX_SETTLED_IN_A_ROW) return true
            notices.addFirst(SpokenText.skipped)
            return false
        }

        /** Stops the adapters and waits for the work to unwind, so no stale stop() hits the next utterance. */
        private suspend fun interrupt(r: Running) {
            running = null
            r.job.cancel()
            speaker.stop()
            listener.stop()
            r.job.join()
        }

        private fun pause() {
            paused = true
            val generation = ++pauseGeneration
            scope.launch {
                delay(focusRetryMs)
                events.send(Event.Resume(generation))
            }
        }

        private fun startNext() {
            notices.removeFirstOrNull()?.let { return start(Work.Notice(it)) }
            queue.expire(clock())
            if (talkWanted) {
                talkWanted = false
                val item = last?.takeIf { clock() - lastAt <= AttentionQueue.MAX_AGE_MS }
                last = null
                if (item != null) {
                    queue.requeueFront(item)
                    queue.next()?.let { return start(Work.Item(it, talk = true)) }
                }
            }
            queue.next()?.let { start(Work.Item(it, talk = false)) }
        }

        private fun start(work: Work) {
            val job = scope.launch {
                val result = try {
                    execute(work)
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    // An adapter failure costs this attempt; the item is retried after a pause.
                    Result.Interrupted(e.javaClass.simpleName)
                }
                events.send(Event.Done(work, result))
            }
            running = Running(work, job)
        }

        /** How the loop ends, or null to go on. */
        private fun finished(work: Work, outcome: Result): End? {
            // Failing after the user decided (e.g. the outcome could not be spoken) still settles the item.
            val result = if (outcome is Result.Interrupted && work is Work.Item && work.decided) {
                Result.Finished(queue.current, answered = work.committed)
            } else {
                outcome
            }
            when (result) {
                Result.Stop -> return End.Stopped
                is Result.Interrupted -> if (work is Work.Item) {
                    if (interrupted(work, result.cause)) return End.RecognitionFailing
                } else {
                    pause()
                }
                is Result.Finished -> if (work is Work.Item) {
                    settledInARow = 0
                    work.item.tag?.let(interruptions::remove)
                    // Answered, or cleared meanwhile (queue.current is the item until the next next()): nothing to talk back to.
                    lastAt = clock()
                    last = if (result.answered || queue.current == null) null else result.item
                    // Refreshed in place while it was wrapping up: that is a new question.
                    val current = queue.current
                    if (current != null && current !== result.item) queue.requeueFront(current)
                }
            }
            return null
        }
    }

    private suspend fun execute(work: Work): Result = when (work) {
        is Work.Notice -> {
            speaker.speak(work.text)
            Result.Finished(null, answered = false)
        }
        is Work.Item -> handle(work)
    }

    private suspend fun handle(work: Work.Item): Result {
        policy.drop()
        var item = work.item
        var talk = work.talk
        var asked = false
        var prompt: String? = if (talk) null else SpokenText.announce(item, lock.locked())
        while (true) {
            if (prompt != null) {
                if (!speaker.speak(prompt)) return Result.Interrupted("speak returned false")
                work.announced = true
            }
            if (!item.canAnswerPermission && !item.canReply) return Result.Finished(item, answered = false)
            val heard = listener.listen()
            // Always decide on the queue's own instance: a same-tag refresh is a different question.
            val fresh = queue.current ?: return Result.Finished(null, answered = false)
            if (fresh !== item) {
                item = fresh
                talk = false
                asked = false
                policy.drop()
                prompt = SpokenText.announce(item, lock.locked())
                continue
            }
            val command = heard?.let(VoiceCommand::parse) ?: VoiceCommand.Unknown
            if (talk) {
                talk = false
                when (command) {
                    VoiceCommand.Repeat -> {
                        prompt = SpokenText.announce(item, lock.locked())
                        continue
                    }
                    VoiceCommand.Skip, VoiceCommand.Stop, is VoiceCommand.Reply -> Unit
                    else -> return Result.Finished(item, answered = false)
                }
            }
            when (val decision = policy.decide(item, command, lock.locked())) {
                is VoiceDecision.Act -> {
                    work.decided = true
                    work.committed = true
                    val outcome = performer.performCapped(decision.request)
                    speaker.speak(SpokenText.outcome(outcome))
                    return Result.Finished(item, answered = outcome.success || outcome == ActionOutcome.AlreadyAnswered)
                }
                is VoiceDecision.Refuse -> {
                    work.decided = true
                    speaker.speak(decision.copy)
                    return Result.Finished(item, answered = false)
                }
                is VoiceDecision.ConfirmReply -> prompt = SpokenText.readBack(decision.text)
                VoiceDecision.Next -> {
                    work.decided = true
                    speaker.speak(SpokenText.skipped)
                    return Result.Finished(item, answered = false)
                }
                VoiceDecision.AskAgain -> {
                    if (asked) {
                        work.decided = true
                        speaker.speak(SpokenText.skipped)
                        return Result.Finished(item, answered = false)
                    }
                    asked = true
                    prompt = SpokenText.announce(item, lock.locked())
                }
                VoiceDecision.StopLoop -> {
                    work.decided = true
                    return Result.Stop
                }
            }
        }
    }

    private companion object {
        const val TAG = "VoiceLoop"

        /** After a focus loss, the item is tried again this much later (and again, while focus is refused). */
        const val FOCUS_RETRY_MS = 3_000L

        /** Interruptions after an item was read out in full before it is skipped. */
        const val MAX_INTERRUPTIONS = 2

        /** Items in a row skipped by [MAX_INTERRUPTIONS] before the loop gives up. */
        const val MAX_SETTLED_IN_A_ROW = 3
    }
}
