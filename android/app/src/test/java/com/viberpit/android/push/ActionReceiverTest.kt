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
    private val http = OkHttpClient.Builder().callTimeout(5, TimeUnit.SECONDS).followRedirects(false).build()

    @Before fun start() {
        manager.cancelAll()
        server = MockWebServer()
        server.start()
        origin = server.url("/").toString().trimEnd('/')
        tokens = TestTokenStores.create(tmp.newFile("tokens.preferences_pb").also { it.delete() })
        runBlocking { tokens.put(origin, DeviceToken("dt1", "ccas2:secret")) }
    }

    @After fun stop() = server.shutdown()

    private fun client(store: DeviceTokenStore = tokens) = ActionClient(store, http)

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

    @Test fun requestRoundTripsThroughTheNotificationIntent() {
        NotificationRenderer(context).render(
            origin,
            PushPayload.parse(
                """{"title":"t","body":"b","url":"/sessions/s1","kind":"needs_input","sessionId":"s1","tag":"session:s1:needs","handBack":true}""",
            )!!,
        )
        val n = shadowOf(manager).allNotifications.single()
        val replyAction = n.actions.single()
        val intent = Intent(shadowOf(replyAction.actionIntent).savedIntent)
        RemoteInput.addResultsToIntent(
            arrayOf(RemoteInput.Builder(ActionReceiver.KEY_REPLY_TEXT).build()),
            intent,
            Bundle().apply { putCharSequence(ActionReceiver.KEY_REPLY_TEXT, "  ship it ") },
        )
        val request = ActionRequest.fromIntent(intent)!!
        assertEquals(ActionRequest.reply(origin, "s1", "ship it", "session:s1:needs", "/sessions/s1"), request)
        assertTrue(!request.toString().contains("ship it"))

        // A Reply with no text, or an intent missing its ids, is not a request.
        val empty = Intent(shadowOf(replyAction.actionIntent).savedIntent)
        assertNull(ActionRequest.fromIntent(empty))
        assertNull(ActionRequest.fromIntent(Intent(ActionReceiver.ACTION_APPROVE)))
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
        ActionReceiver.handle(ActionRequest.fromIntent(approveIntent)!!, client(), renderer)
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
