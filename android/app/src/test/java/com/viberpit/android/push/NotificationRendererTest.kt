package com.viberpit.android.push

import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import androidx.core.app.NotificationCompat
import androidx.test.core.app.ApplicationProvider
import com.viberpit.android.web.WebHostActivity
import kotlinx.coroutines.runBlocking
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
class NotificationRendererTest {
    private val context: Context = ApplicationProvider.getApplicationContext()
    private val manager = context.getSystemService(NotificationManager::class.java)
    private val origin = "https://edge.tail1234.ts.net"

    @Before fun reset() = manager.cancelAll()

    private fun payload(json: String) = PushPayload.parse(json)!!

    private fun permission(dangerous: Boolean) = payload(
        """{"title":"Bash wants to run","body":"ls","url":"/sessions/s1","tag":"perm:p1","kind":"permission_needed",
           "sessionId":"s1","permId":"p1","tool":"Bash","dangerous":$dangerous}""",
    )

    private fun posted(): List<Notification> = shadowOf(manager).allNotifications

    private fun action(n: Notification, title: String): Notification.Action =
        n.actions.orEmpty().first { it.title.toString() == title }

    @Test fun channelsAreCreatedWithStableIdsNamesAndImportance() {
        Channels.ensure(context)
        val expected = mapOf(
            "permission" to ("Permission requests" to NotificationManager.IMPORTANCE_HIGH),
            "needs_you" to ("Needs you" to NotificationManager.IMPORTANCE_HIGH),
            "decision" to ("Decisions" to NotificationManager.IMPORTANCE_DEFAULT),
            "done" to ("Finished sessions" to NotificationManager.IMPORTANCE_LOW),
            "ci" to ("CI and PRs" to NotificationManager.IMPORTANCE_DEFAULT),
            "other" to ("Other" to NotificationManager.IMPORTANCE_LOW),
            "voice" to ("Voice loop" to NotificationManager.IMPORTANCE_LOW),
            "progress" to ("Session progress" to NotificationManager.IMPORTANCE_LOW),
        )
        for ((id, spec) in expected) {
            val ch = manager.getNotificationChannel(id)
            assertNotNull(id, ch)
            assertEquals(spec.first, ch.name.toString())
            assertEquals(spec.second, ch.importance)
        }
        assertEquals(expected.size, manager.notificationChannels.size)
    }

    @Test fun eachKindPicksItsChannel() {
        val cases = mapOf(
            "permission_needed" to "permission",
            "needs_input" to "needs_you",
            "decision_needed" to "decision",
            "session_ended" to "done",
            "pr_broke" to "ci",
            "pr_merged" to "ci",
            "ci_systemic_red" to "ci",
            "ci_spend_alarm" to "ci",
            "deploy_failed" to "other",
            "something_new" to "other",
            "" to "other",
        )
        for ((kind, channel) in cases) {
            assertEquals(kind, channel, Channels.forKind(kind).id)
        }
    }

    @Test fun permissionHasApproveAndDeny() {
        NotificationRenderer(context).render(origin, permission(dangerous = false))
        val n = posted().single()
        assertEquals("permission", n.channelId)
        assertEquals(listOf("Approve", "Deny"), n.actions.map { it.title.toString() })
        assertFalse(action(n, "Approve").isAuthenticationRequired)
        assertFalse(action(n, "Deny").isAuthenticationRequired)
        val approve = shadowOf(action(n, "Approve").actionIntent)
        assertTrue(approve.isBroadcast)
        assertEquals(ActionReceiver.ACTION_APPROVE, approve.savedIntent.action)
        assertEquals(origin, approve.savedIntent.getStringExtra(ActionReceiver.EXTRA_ORIGIN))
        assertEquals("s1", approve.savedIntent.getStringExtra(ActionReceiver.EXTRA_SESSION_ID))
        assertEquals("p1", approve.savedIntent.getStringExtra(ActionReceiver.EXTRA_PERM_ID))
        assertEquals("perm:p1", approve.savedIntent.getStringExtra(ActionReceiver.EXTRA_TAG))
        assertEquals(ActionReceiver.ACTION_DENY, shadowOf(action(n, "Deny").actionIntent).savedIntent.action)
    }

    @Test fun dangerousApproveRequiresUnlockOnApi31Plus() {
        NotificationRenderer(context, sdkInt = 31).render(origin, permission(dangerous = true))
        val n = posted().single()
        assertTrue(action(n, "Approve").isAuthenticationRequired)
        assertTrue(shadowOf(action(n, "Approve").actionIntent).isBroadcast)
        // Deny never asks for an unlock.
        assertFalse(action(n, "Deny").isAuthenticationRequired)
        assertTrue(shadowOf(action(n, "Deny").actionIntent).isBroadcast)
    }

    @Test fun wearablesGetOnlyDenyOnADangerousCard() {
        NotificationRenderer(context).render(origin, permission(dangerous = true))
        val wear = NotificationCompat.WearableExtender(posted().single())
        assertEquals(listOf("Deny"), wear.actions.map { it.title.toString() })

        manager.cancelAll()
        NotificationRenderer(context).render(origin, permission(dangerous = false))
        // No override: a bridged device shows the phone's Approve and Deny.
        assertTrue(NotificationCompat.WearableExtender(posted().single()).actions.isEmpty())
    }

    @Test fun dangerousApproveOnApi28To30OpensTheSession() {
        NotificationRenderer(context, sdkInt = 30).render(origin, permission(dangerous = true))
        val n = posted().single()
        val approve = shadowOf(action(n, "Approve").actionIntent)
        assertTrue(approve.isActivity)
        assertEquals(WebHostActivity.NOTIFICATION_LINK, approve.savedIntent.component?.className)
        assertEquals("/sessions/s1", approve.savedIntent.getStringExtra(WebHostActivity.EXTRA_PATH))
        assertEquals(origin, approve.savedIntent.getStringExtra(WebHostActivity.EXTRA_ORIGIN))
        assertTrue(shadowOf(action(n, "Deny").actionIntent).isBroadcast)
    }

    @Test fun permissionWithoutIdsHasNoActions() {
        NotificationRenderer(context).render(origin, payload("""{"title":"t","kind":"permission_needed","tag":"perm:x"}"""))
        assertTrue(posted().single().actions.isNullOrEmpty())
    }

    @Test fun needsInputUsesMessagingStyleAndReplyOnlyOnHandBack() {
        NotificationRenderer(context).render(
            origin,
            payload("""{"title":"viberpit #12","body":"Which branch?","url":"/sessions/s1","kind":"needs_input","sessionId":"s1","tag":"session:s1:needs","handBack":true}"""),
        )
        val n = posted().single()
        assertEquals("needs_you", n.channelId)
        assertNotNull(NotificationCompat.MessagingStyle.extractMessagingStyleFromNotification(n))
        val reply = action(n, "Reply")
        assertEquals(ActionReceiver.KEY_REPLY_TEXT, reply.remoteInputs.single().resultKey)
        assertEquals(ActionReceiver.ACTION_REPLY, shadowOf(reply.actionIntent).savedIntent.action)
        assertTrue(shadowOf(reply.actionIntent).isBroadcast)

        manager.cancelAll()
        NotificationRenderer(context).render(
            origin,
            payload("""{"title":"t","body":"b","kind":"needs_input","sessionId":"s1","tag":"session:s1:needs","handBack":false}"""),
        )
        assertTrue(posted().single().actions.isNullOrEmpty())
    }

    @Test fun decisionsAreTapOnly() {
        NotificationRenderer(context).render(origin, payload("""{"title":"Pick one","kind":"decision_needed","proposalId":"d1","tag":"decision:d1","url":"/decisions/d1"}"""))
        val n = posted().single()
        assertEquals("decision", n.channelId)
        assertTrue(n.actions.isNullOrEmpty())
        val tap = shadowOf(n.contentIntent)
        assertTrue(tap.isActivity)
        assertEquals("/decisions/d1", tap.savedIntent.getStringExtra(WebHostActivity.EXTRA_PATH))
        assertEquals(origin, tap.savedIntent.getStringExtra(WebHostActivity.EXTRA_ORIGIN))
    }

    @Test fun notificationsGroupPerSession() {
        NotificationRenderer(context).render(origin, permission(dangerous = false))
        assertEquals("session:s1", posted().single().group)
    }

    @Test fun sameTagReplacesAndClearCancelsByTag() {
        val r = NotificationRenderer(context)
        r.render(origin, permission(dangerous = false))
        r.render(origin, permission(dangerous = false))
        r.render(origin, payload("""{"title":"other","kind":"session_ended","sessionId":"s2","tag":"session:s2:done"}"""))
        assertEquals(2, posted().size)
        assertEquals(NotificationRenderer.idFor("perm:p1"), shadowOf(manager).activeNotifications.first { it.tag == "perm:p1" }.id)

        r.render(origin, payload("""{"kind":"clear","tag":"perm:p1"}"""))
        assertEquals(listOf("session:s2:done"), shadowOf(manager).activeNotifications.map { it.tag })
    }

    @Test fun untaggedPayloadsShareTheGenericTag() {
        val r = NotificationRenderer(context)
        r.render(origin, payload("""{"title":"a"}"""))
        r.render(origin, payload("""{"title":"b"}"""))
        val active = shadowOf(manager).activeNotifications
        assertEquals(1, active.size)
        assertEquals(NotificationRenderer.GENERIC_TAG, active.single().tag)
        assertEquals("other", active.single().notification.channelId)
    }

    @Test fun outcomeReplacesTheNotificationAndSuccessTimesOut() {
        val r = NotificationRenderer(context)
        r.render(origin, permission(dangerous = false))
        r.showOutcome(ActionRequest.approve(origin, "s1", "p1", "perm:p1", "/sessions/s1"), ActionOutcome.Approved)
        val n = shadowOf(manager).activeNotifications.single { it.tag == "perm:p1" }.notification
        assertEquals("Approved", n.extras.getCharSequence(Notification.EXTRA_TITLE).toString())
        assertTrue(n.actions.isNullOrEmpty())
        assertEquals(4_000L, n.timeoutAfter)
        assertEquals("permission", n.channelId)

        r.showOutcome(ActionRequest.approve(origin, "s1", "p1", "perm:p1", "/sessions/s1"), ActionOutcome.AlreadyAnswered)
        val gone = shadowOf(manager).activeNotifications.single { it.tag == "perm:p1" }.notification
        assertEquals("Already answered", gone.extras.getCharSequence(Notification.EXTRA_TITLE).toString())
        assertEquals(0L, gone.timeoutAfter)
    }

    @Test fun signInOutcomeOpensTheApp() {
        val r = NotificationRenderer(context)
        r.showOutcome(ActionRequest.reply(origin, "s1", "hi", "session:s1:needs", "/sessions/s1"), ActionOutcome.SignIn)
        val n = shadowOf(manager).activeNotifications.single().notification
        assertEquals("Sign in to ViberPit to answer", n.extras.getCharSequence(Notification.EXTRA_TITLE).toString())
        assertEquals("needs_you", n.channelId)
        val tap: PendingIntent = n.contentIntent
        assertTrue(shadowOf(tap).isActivity)
        assertEquals(origin, shadowOf(tap).savedIntent.getStringExtra(WebHostActivity.EXTRA_ORIGIN))
        assertNull(n.actions)
    }

    @Test fun onlyAnActiveOrErroredRegistrationIsRendered() {
        assertTrue(NotificationRenderer.renders(PushRecord("https://up/e", PushState.Active)))
        assertTrue(NotificationRenderer.renders(PushRecord("https://up/e", PushState.Error("5xx"))))
        // A revoked/expired token (NeedsSignIn) means the server must no longer reach this
        // phone: a late message is dropped, as for a removed server.
        assertFalse(NotificationRenderer.renders(PushRecord("https://up/e", PushState.NeedsSignIn)))
        assertFalse(NotificationRenderer.renders(PushRecord(null, PushState.NoDistributor)))
        assertFalse(NotificationRenderer.renders(PushRecord(null, PushState.ServerHasNoPush)))
        assertFalse(NotificationRenderer.renders(null))
    }

    @Test fun aWidgetRefreshThatNeverCompletesDoesNotHoldBackTheNotification() {
        val hung = kotlinx.coroutines.CompletableDeferred<Unit>()
        val reached = java.util.concurrent.CountDownLatch(1)
        try {
            runBlocking { PushRecordStore.get(context).put(origin, PushRecord("https://up/e", PushState.Active)) }
            NotificationRenderer.install(context) { _, _ -> reached.countDown(); hung.await() }
            PushMessageSink.current.deliver(origin, """{"title":"Bash wants to run","body":"ls","url":"/sessions/s1","tag":"perm:p1","kind":"permission_needed","sessionId":"s1","permId":"p1","tool":"Bash","dangerous":false}""")
            val deadline = System.currentTimeMillis() + 5_000
            while (posted().isEmpty() && System.currentTimeMillis() < deadline) Thread.sleep(10)
            assertTrue(reached.await(5, java.util.concurrent.TimeUnit.SECONDS))
            assertEquals(1, posted().size)
        } finally {
            hung.complete(Unit)
            PushMessageSink.current = PushMessageSink { _, _ -> }
        }
    }
}
