package com.viberpit.android.push

import android.app.Notification
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.os.Bundle
import androidx.core.app.RemoteInput
import androidx.test.core.app.ApplicationProvider
import com.viberpit.android.auth.AesGcmTokenCipher
import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TestTokenStores
import com.viberpit.android.auth.TokenLookup
import com.viberpit.android.server.ServerStore
import kotlinx.coroutines.runBlocking
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.SocketPolicy
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import java.io.IOException
import java.util.concurrent.TimeUnit

@RunWith(RobolectricTestRunner::class)
class ActionReceiverTest {
    @get:Rule val tmp = TemporaryFolder()

    private val context: Context = ApplicationProvider.getApplicationContext()
    private val manager = context.getSystemService(NotificationManager::class.java)
    private lateinit var server: MockWebServer
    private lateinit var origin: String
    private lateinit var tokens: DeviceTokenStore
    private lateinit var servers: ServerStore
    private val targets get() = ReplyTargets(context)
    private val http = OkHttpClient.Builder().callTimeout(5, TimeUnit.SECONDS).followRedirects(false).build()

    @Before fun start() {
        manager.cancelAll()
        server = MockWebServer()
        server.start()
        origin = server.url("/").toString().trimEnd('/')
        tokens = TestTokenStores.create(tmp.newFile("tokens.preferences_pb").also { it.delete() })
        servers = ServerStore.create(tmp.newFile("servers.preferences_pb").also { it.delete() }, tokens)
        runBlocking {
            tokens.put(origin, DeviceToken("dt1", "ccas2:secret"))
            servers.add(origin, "dev")
        }
    }

    @After fun stop() = server.shutdown()

    private fun client(store: DeviceTokenStore = tokens) = ActionClient(store, servers, http)

    private val approve get() = ActionRequest.approve(origin, "s 1", "p/1", "perm:p/1", "/sessions/s1")
    private val deny get() = ActionRequest.deny(origin, "s1", "p1", "perm:p1", "/sessions/s1")
    private val reply get() = ActionRequest.reply(origin, "s1", "use main", "session:s1:needs", "/sessions/s1")

    private fun answer(code: Int, body: String = "{}") = server.enqueue(MockResponse().setResponseCode(code).setBody(body))

    @Test fun approvePostsAllowWithTheDeviceToken() = runBlocking {
        answer(200)
        assertEquals(ActionOutcome.Approved, client().perform(approve))
        val r = server.takeRequest()
        assertEquals("POST", r.method)
        assertEquals("/api/sessions/s%201/permissions/p%2F1", r.requestUrl!!.encodedPath)
        assertEquals("allow", JSONObject(r.body.readUtf8()).getString("decision"))
        assertEquals("Bearer ccas2:secret", r.getHeader("Authorization"))
    }

    @Test fun denyPostsDeny() = runBlocking {
        answer(204, "")
        assertEquals(ActionOutcome.Denied, client().perform(deny))
        val r = server.takeRequest()
        assertEquals("/api/sessions/s1/permissions/p1", r.requestUrl!!.encodedPath)
        assertEquals("deny", JSONObject(r.body.readUtf8()).getString("decision"))
    }

    @Test fun replyPostsThePrompt() = runBlocking {
        answer(200)
        assertEquals(ActionOutcome.Sent, client().perform(reply))
        val r = server.takeRequest()
        assertEquals("/api/sessions/s1/prompt", r.requestUrl!!.encodedPath)
        assertEquals("use main", JSONObject(r.body.readUtf8()).getString("text"))
    }

    @Test fun answeredElsewhereIsAlreadyAnswered() = runBlocking {
        answer(404, """{"code":"PERMISSION_NOT_PENDING"}""")
        assertEquals(ActionOutcome.AlreadyAnswered, client().perform(approve))
        answer(409)
        assertEquals(ActionOutcome.AlreadyAnswered, client().perform(deny))
        // One request per tap: nothing is retried, so nothing is approved twice.
        assertEquals(2, server.requestCount)
    }

    @Test fun unauthorizedForgetsTheTokenAndAsksToSignIn() = runBlocking {
        answer(401)
        assertEquals(ActionOutcome.SignIn, client().perform(approve))
        assertEquals(TokenLookup.Absent, tokens.lookup(origin))
    }

    @Test fun otherHttpErrorsAreAGenericFailure() = runBlocking {
        answer(403)
        assertEquals(ActionOutcome.Failed, client().perform(approve))
        answer(500)
        assertEquals(ActionOutcome.Failed, client().perform(reply))
        // Only a 401 clears the token.
        assertTrue(tokens.lookup(origin) is TokenLookup.Present)
    }

    @Test fun networkErrorIsUnreachable() = runBlocking {
        server.enqueue(MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AT_START))
        assertEquals(ActionOutcome.Unreachable, client().perform(approve))
    }

    @Test fun noTokenNeverSends() = runBlocking {
        tokens.clear(origin)
        assertEquals(ActionOutcome.SignIn, client().perform(approve))
        assertEquals(0, server.requestCount)
    }

    @Test fun unreadableTokenNeverSendsNorClears() = runBlocking {
        val key = TestTokenStores.softwareKey()
        val flaky = TestTokenStores.FlakyCipher(AesGcmTokenCipher { key })
        val store = DeviceTokenStore.create(tmp.newFile("flaky.preferences_pb").also { it.delete() }, flaky)
        store.put(origin, DeviceToken("dt1", "ccas2:secret"))
        flaky.failWith = java.security.ProviderException("keystore busy")
        assertEquals(ActionOutcome.Failed, client(store).perform(approve))
        assertEquals(0, server.requestCount)
        flaky.failWith = null
        assertTrue(store.lookup(origin) is TokenLookup.Present)
    }

    @Test fun outcomeCopy() {
        assertEquals("Approved", ActionOutcome.Approved.copy)
        assertEquals("Denied", ActionOutcome.Denied.copy)
        assertEquals("Sent", ActionOutcome.Sent.copy)
        assertEquals("Already answered", ActionOutcome.AlreadyAnswered.copy)
        assertEquals("Sign in to ViberPit to answer", ActionOutcome.SignIn.copy)
        assertEquals("Couldn't reach the server — tap to open", ActionOutcome.Unreachable.copy)
    }

    private fun renderReply(): Intent {
        NotificationRenderer(context).render(
            origin,
            PushPayload.parse(
                """{"title":"t","body":"b","url":"/sessions/s1","kind":"needs_input","sessionId":"s1","tag":"session:s1:needs","handBack":true}""",
            )!!,
        )
        val replyAction = shadowOf(manager).allNotifications.single().actions.single()
        return Intent(shadowOf(replyAction.actionIntent).savedIntent)
    }

    private fun withText(intent: Intent, text: String) = intent.also {
        RemoteInput.addResultsToIntent(
            arrayOf(RemoteInput.Builder(ActionReceiver.KEY_REPLY_TEXT).build()),
            it,
            Bundle().apply { putCharSequence(ActionReceiver.KEY_REPLY_TEXT, text) },
        )
    }

    @Test fun replyRoundTripsThroughTheNotificationIntent() {
        val intent = renderReply()
        // The mutable Reply intent carries no identifying extras, only a nonce in its data URI.
        assertNull(intent.getStringExtra(ActionReceiver.EXTRA_ORIGIN))
        assertNull(intent.getStringExtra(ActionReceiver.EXTRA_SESSION_ID))
        val request = ActionRequest.fromIntent(withText(intent, "  ship it "), targets)!!
        assertEquals(ActionRequest.reply(origin, "s1", "ship it", "session:s1:needs", "/sessions/s1"), request)
        assertTrue(!request.toString().contains("ship it"))
        // Single use: the same nonce never sends twice.
        assertNull(ActionRequest.fromIntent(intent, targets))
    }

    @Test fun tamperedReplyExtrasAreIgnored() {
        // Whoever fires a mutable PendingIntent can fill in extras; they must not steer the prompt.
        val intent = withText(renderReply(), "ship it")
            .putExtra(ActionReceiver.EXTRA_ORIGIN, "https://evil.example")
            .putExtra(ActionReceiver.EXTRA_SESSION_ID, "other-session")
            .putExtra(ActionReceiver.EXTRA_TAG, "perm:other")
            .putExtra(ActionReceiver.EXTRA_URL, "https://evil.example/x")
        assertEquals(
            ActionRequest.reply(origin, "s1", "ship it", "session:s1:needs", "/sessions/s1"),
            ActionRequest.fromIntent(intent, targets),
        )
    }

    @Test fun replyWithUnknownNonceIsNotARequest() {
        val forged = withText(
            Intent(ActionReceiver.ACTION_REPLY)
                .setData(android.net.Uri.parse("viberpit-notification://reply/not-a-real-nonce"))
                .putExtra(ActionReceiver.EXTRA_ORIGIN, origin)
                .putExtra(ActionReceiver.EXTRA_SESSION_ID, "s1")
                .putExtra(ActionReceiver.EXTRA_TAG, "session:s1:needs"),
            "hi",
        )
        assertNull(ActionRequest.fromIntent(forged, targets))
        assertEquals(0, server.requestCount)
    }

    @Test fun blankReplyIsNotARequestAndKeepsTheTarget() {
        val intent = renderReply()
        assertNull(ActionRequest.fromIntent(withText(Intent(intent), "   "), targets))
        assertNull(ActionRequest.fromIntent(Intent(intent), targets))
        // The target was not consumed: a real reply still goes through.
        assertEquals("s1", ActionRequest.fromIntent(withText(intent, "ok"), targets)!!.sessionId)
    }

    @Test fun approveIntentNeedsSafeIds() {
        fun approve(sessionId: String, permId: String) = Intent(ActionReceiver.ACTION_APPROVE)
            .putExtra(ActionReceiver.EXTRA_ORIGIN, origin)
            .putExtra(ActionReceiver.EXTRA_SESSION_ID, sessionId)
            .putExtra(ActionReceiver.EXTRA_PERM_ID, permId)
            .putExtra(ActionReceiver.EXTRA_TAG, "perm:p1")
        assertEquals("p1", ActionRequest.fromIntent(approve("s1", "p1"), targets)!!.permId)
        for ((sid, pid) in listOf("." to "p1", ".." to "p1", "" to "p1", "s1" to ".", "s1" to "..", "s1" to "")) {
            assertNull("$sid/$pid", ActionRequest.fromIntent(approve(sid, pid), targets))
        }
        assertNull(ActionRequest.fromIntent(Intent(ActionReceiver.ACTION_APPROVE), targets))
    }

    @Test fun originThatIsNotASavedServerNeverSends() = runBlocking {
        servers.remove(origin)
        tokens.put(origin, DeviceToken("dt1", "ccas2:secret")) // a token alone is not enough
        assertEquals(ActionOutcome.Failed, client().perform(approve))
        assertEquals(ActionOutcome.Failed, client().perform(reply))
        assertEquals(0, server.requestCount)
    }

    @Test fun replyFailuresHaveTheirOwnCopy() = runBlocking {
        answer(404)
        assertEquals(ActionOutcome.SessionNotFound, client().perform(reply))
        answer(409)
        assertEquals(ActionOutcome.SendFailed, client().perform(reply))
        assertEquals("Session not found — open ViberPit", ActionOutcome.SessionNotFound.copy)
        assertEquals("Couldn't send — open ViberPit", ActionOutcome.SendFailed.copy)
    }

    @Test fun handleShowsTheOutcomeInPlace() = runBlocking {
        val renderer = NotificationRenderer(context)
        renderer.render(
            origin,
            PushPayload.parse(
                """{"title":"t","url":"/sessions/s1","tag":"perm:p1","kind":"permission_needed","sessionId":"s1","permId":"p1"}""",
            )!!,
        )
        val approveIntent = shadowOf(shadowOf(manager).allNotifications.single().actions.first().actionIntent).savedIntent
        answer(404)
        ActionReceiver.handle(ActionRequest.fromIntent(approveIntent, targets)!!, client(), renderer)
        val shown = shadowOf(manager).activeNotifications.single { it.tag == "perm:p1" }.notification
        assertEquals("Already answered", shown.extras.getCharSequence(Notification.EXTRA_TITLE).toString())
    }

    @Test fun handleTimesOutAsUnreachable() = runBlocking {
        val renderer = NotificationRenderer(context)
        val slow = object : ActionPerformer {
            override suspend fun perform(request: ActionRequest): ActionOutcome {
                kotlinx.coroutines.delay(60_000)
                throw IOException("never")
            }
        }
        ActionReceiver.handle(deny, slow, renderer, timeoutMs = 50)
        val shown = shadowOf(manager).activeNotifications.single().notification
        assertEquals("Couldn't reach the server — tap to open", shown.extras.getCharSequence(Notification.EXTRA_TITLE).toString())
    }
}
