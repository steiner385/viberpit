package com.viberpit.android.voice

import android.app.Application
import android.app.Notification
import android.app.NotificationManager
import androidx.test.core.app.ApplicationProvider
import com.viberpit.android.push.NotificationRenderer
import com.viberpit.android.web.WebHostActivity
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.flow.receiveAsFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.yield
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf

@RunWith(RobolectricTestRunner::class)
class ProgressNotifierTest {
    private val app: Application = ApplicationProvider.getApplicationContext()
    private val manager = app.getSystemService(NotificationManager::class.java)
    private val origin = "https://edge.tail1234.ts.net"
    private var now = 1_000_000L
    private val notifier by lazy { ProgressNotifier(app) { now } }
    private val fix = Followed(origin, "s1", "Fix the build", startedAt = 500_000L)

    @Before fun reset() {
        manager.cancelAll()
        VoiceControl.setFollowForTests(null)
    }

    @After fun tearDown() {
        VoiceControl.setFollowForTests(null)
        VoiceControl.report(VoiceMode.Off)
    }

    private fun phase(id: String, phase: Phase) = SessionPhase(id, "x", phase)

    private fun status(id: String, phase: Phase) = WatchFrame.Status(phase(id, phase))

    private fun shown(sessionId: String = "s1"): Notification? {
        val tag = ProgressNotifier.tag(sessionId)
        return shadowOf(manager).getNotification(tag, NotificationRenderer.idFor(tag))
    }

    private fun title(n: Notification?) = n?.extras?.getCharSequence(Notification.EXTRA_TITLE)?.toString()

    private fun ongoing(n: Notification) = n.flags and Notification.FLAG_ONGOING_EVENT != 0

    @Test fun workingShowsAnOngoingChronometerFromThatFrame() {
        assertFalse(notifier.update(fix, status("s1", Phase.Working)))
        val n = shown()!!
        assertEquals("Fix the build · Working", title(n))
        assertEquals("progress", n.channelId)
        assertTrue(ongoing(n))
        assertTrue(n.extras.getBoolean(Notification.EXTRA_SHOW_CHRONOMETER))
        assertEquals(1_000_000L, n.`when`)

        // A later Working frame keeps the chronometer running from the first one.
        now = 2_000_000L
        notifier.update(fix, status("s1", Phase.Working))
        assertEquals(1_000_000L, shown()!!.`when`)
    }

    @Test fun needsYouRemovesTheProgressNotification() {
        notifier.update(fix, status("s1", Phase.Working))
        assertFalse(notifier.update(fix, status("s1", Phase.NeedsYou)))
        assertNull(shown())
    }

    @Test fun finishedIsNotOngoingTimesOutAndEndsTheFollow() {
        notifier.update(fix, status("s1", Phase.Working))
        assertTrue(notifier.update(fix, status("s1", Phase.Finished)))
        val n = shown()!!
        assertEquals("Fix the build · Finished", title(n))
        assertFalse(ongoing(n))
        assertEquals(10_000L, n.timeoutAfter)
        assertFalse(n.extras.getBoolean(Notification.EXTRA_SHOW_CHRONOMETER))
    }

    @Test fun otherIsIdleAndReconnectingSaysSo() {
        notifier.update(fix, status("s1", Phase.Other))
        assertEquals("Fix the build · Idle", title(shown()))
        assertTrue(ongoing(shown()!!))
        notifier.update(fix, WatchFrame.Reconnecting(1))
        assertEquals("Fix the build · Reconnecting…", title(shown()))
        assertTrue(ongoing(shown()!!))
    }

    @Test fun theSnapshotSetsTheInitialStateAndOtherSessionsAreIgnored() {
        notifier.update(fix, WatchFrame.Snapshot(listOf(phase("s0", Phase.Finished), phase("s1", Phase.Other))))
        assertEquals("Fix the build · Idle", title(shown()))
        assertFalse(notifier.update(fix, status("s0", Phase.Finished)))
        assertEquals("Fix the build · Idle", title(shown()))
        assertNull(shown("s0"))
    }

    @Test fun nothingIsShownWithoutAFollow() {
        notifier.update(null, status("s1", Phase.Working))
        assertTrue(shadowOf(manager).allNotifications.isEmpty())
    }

    @Test fun aNewFollowReplacesTheOldOneFromWhatTheWatchAlreadySaid() {
        notifier.update(fix, WatchFrame.Snapshot(listOf(phase("s1", Phase.Working), phase("s2", Phase.Other))))
        val other = Followed(origin, "s2", "Docs", startedAt = 7L)
        notifier.follow(other)
        assertNull(shown("s1"))
        assertEquals("Docs · Idle", title(shown("s2")))
        notifier.follow(null)
        assertNull(shown("s2"))
    }

    @Test fun followingAnAlreadyFinishedSessionEndsTheFollowAtOnce() {
        notifier.update(null, WatchFrame.Snapshot(listOf(phase("s1", Phase.Finished))))
        assertTrue(notifier.follow(fix))
        assertEquals("Fix the build · Finished", title(shown()))
        assertFalse(ongoing(shown()!!))
    }

    /** The resting state of a session is finished: following one must not leave FollowOnly running. */
    @Test fun theConsumerEndsAFollowOfAnAlreadyFinishedSession() = runBlocking {
        val frames = Channel<WatchFrame>(Channel.UNLIMITED)
        val job = launch { ProgressNotifier.watch(app, origin, frames.receiveAsFlow()) { now } }
        frames.send(WatchFrame.Snapshot(listOf(phase("s1", Phase.Finished))))
        repeat(5) { yield() }
        VoiceControl.setFollowForTests(fix)
        repeat(5) { yield() }
        assertNull(VoiceControl.followed.value)
        frames.close()
        job.join()
    }

    @Test fun followingAWorkingSessionStartsTheChronometerAtTheFollow() {
        notifier.update(null, WatchFrame.Snapshot(listOf(phase("s1", Phase.Working))))
        notifier.follow(fix)
        assertEquals(fix.startedAt, shown()!!.`when`)
    }

    @Test fun aBlankTitleStillReadsAsASession() {
        notifier.update(fix.copy(title = " "), status("s1", Phase.Working))
        assertEquals("Session · Working", title(shown()))
    }

    @Test fun theTapOpensTheSessionThroughTheNotificationLinkImmutably() {
        notifier.update(fix, status("s1", Phase.Working))
        val tap = shown()!!.contentIntent
        assertTrue(tap.isImmutable)
        val intent = shadowOf(tap).savedIntent
        assertEquals(WebHostActivity.NOTIFICATION_LINK, intent.component?.className)
        assertEquals("/session/s1", intent.getStringExtra(WebHostActivity.EXTRA_PATH))
        assertEquals(origin, intent.getStringExtra(WebHostActivity.EXTRA_ORIGIN))
    }

    /** The service's consumer: follows [VoiceControl.followed], ends the follow when the session finishes. */
    @Test fun theConsumerTracksTheProcessWideFollowAndEndsItOnFinished() = runBlocking {
        val frames = Channel<WatchFrame>(Channel.UNLIMITED)
        val job = launch { ProgressNotifier.watch(app, origin, frames.receiveAsFlow()) { now } }
        frames.send(WatchFrame.Snapshot(listOf(phase("s1", Phase.Working))))
        repeat(5) { yield() }
        assertNull(shown())

        VoiceControl.setFollowForTests(fix)
        repeat(5) { yield() }
        assertEquals("Fix the build · Working", title(shown()))

        // Another server's follow is not this watch's.
        VoiceControl.setFollowForTests(fix.copy(origin = "https://other.example"))
        repeat(5) { yield() }
        assertNull(shown())

        VoiceControl.setFollowForTests(fix)
        repeat(5) { yield() }
        frames.send(status("s1", Phase.Finished))
        repeat(5) { yield() }
        assertEquals("Fix the build · Finished", title(shown()))
        assertNull(VoiceControl.followed.value)
        // The follow ended, but the Finished line stays until its timeout.
        repeat(5) { yield() }
        assertNotNull(shown())

        frames.close()
        job.join()
    }
}
