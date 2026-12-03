package com.viberpit.android.voice

import android.Manifest
import android.app.Application
import androidx.test.core.app.ApplicationProvider
import com.viberpit.android.auth.DeviceApi
import com.viberpit.android.auth.DeviceAuth
import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.TestTokenStores
import kotlinx.coroutines.runBlocking
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import java.io.File

@RunWith(RobolectricTestRunner::class)
class VoiceControlTest {
    @get:Rule val tmp = TemporaryFolder()

    private val app: Application = ApplicationProvider.getApplicationContext()
    private val origin = "https://edge.tail1234.ts.net"
    private lateinit var runtime: FakeVoiceRuntime

    @Before fun setUp() {
        runtime = FakeVoiceRuntime(tmp.root)
        VoiceControl.runtime = { runtime }
        VoiceControl.report(VoiceMode.Off)
        VoiceControl.setFollowForTests(null)
    }

    @After fun tearDown() {
        VoiceControl.runtime = ::AndroidVoiceRuntime
        VoiceControl.foregroundStarter = VoiceControl.defaultForegroundStarter
        VoiceControl.report(VoiceMode.Off)
        VoiceControl.setFollowForTests(null)
    }

    @Test fun aRefusedForegroundStartReturnsFalseInsteadOfCrashing() {
        shadowOf(app).grantPermissions(Manifest.permission.RECORD_AUDIO, Manifest.permission.POST_NOTIFICATIONS)
        VoiceControl.foregroundStarter = { _, _ -> throw android.app.ForegroundServiceStartNotAllowedException("background") }
        assertFalse(VoiceControl.start(app, VoiceMode.Voice))
        assertFalse(VoiceControl.start(app, VoiceMode.FollowOnly))
    }

    @Test fun missingRecordAudioStartsNoServiceAndOpensTheStartActivity() {
        shadowOf(app).grantPermissions(Manifest.permission.POST_NOTIFICATIONS)
        shadowOf(app).denyPermissions(Manifest.permission.RECORD_AUDIO)

        assertFalse(VoiceControl.start(app, VoiceMode.Voice))

        assertNull(shadowOf(app).nextStartedService)
        val opened = shadowOf(app).nextStartedActivity
        assertEquals(VoiceStartActivity::class.java.name, opened.component?.className)
    }

    @Test fun missingNotificationPermissionAlsoRefusesVoice() {
        shadowOf(app).grantPermissions(Manifest.permission.RECORD_AUDIO)
        shadowOf(app).denyPermissions(Manifest.permission.POST_NOTIFICATIONS)

        assertFalse(VoiceControl.start(app, VoiceMode.Voice))
        assertNull(shadowOf(app).nextStartedService)
        assertEquals(listOf(Manifest.permission.POST_NOTIFICATIONS), VoiceControl.missingPermissions(app))
    }

    @Test fun grantedVoiceStartsTheServiceInVoiceMode() {
        shadowOf(app).grantPermissions(Manifest.permission.RECORD_AUDIO, Manifest.permission.POST_NOTIFICATIONS)

        assertTrue(VoiceControl.start(app, VoiceMode.Voice))

        val started = shadowOf(app).nextStartedService
        assertEquals(VoiceService::class.java.name, started.component?.className)
        assertEquals(VoiceMode.Voice.name, started.getStringExtra(VoiceService.EXTRA_MODE))
    }

    @Test fun followOnlyNeedsNoMicrophone() {
        shadowOf(app).denyPermissions(Manifest.permission.RECORD_AUDIO)

        assertTrue(VoiceControl.start(app, VoiceMode.FollowOnly, followTitle = "Fix the build"))

        val started = shadowOf(app).nextStartedService
        assertEquals(VoiceMode.FollowOnly.name, started.getStringExtra(VoiceService.EXTRA_MODE))
        assertEquals("Fix the build", started.getStringExtra(VoiceService.EXTRA_TITLE))
    }

    @Test fun stopStopsTheService() {
        VoiceControl.stop(app)
        assertEquals(VoiceService::class.java.name, shadowOf(app).nextStoppedService?.component?.className)
    }

    private var signedIn = false

    /** [VoiceControl.follow] on [at], with [origin] the active server. */
    private fun follow(sessionId: String, title: String, at: String = origin): Boolean {
        if (!signedIn) runtime.signIn(origin).also { signedIn = true }
        return runBlocking { VoiceControl.follow(app, at, sessionId, title) }
    }

    @Test fun followRefusesAServerThatIsNotTheActiveOne() {
        assertFalse(follow("s1", "x", at = "https://other.example"))
        assertNull(VoiceControl.followed.value)
        assertNull(shadowOf(app).nextStartedService)
    }

    @Test fun followWithNoActiveServerIsRefused() {
        assertFalse(runBlocking { VoiceControl.follow(app, origin, "s1", "x") })
        assertNull(VoiceControl.followed.value)
    }

    /** Voice was asked for but the service has not reported yet: a follow joins it, never replaces it. */
    @Test fun followRightAfterStartingVoiceKeepsVoice() {
        shadowOf(app).grantPermissions(Manifest.permission.RECORD_AUDIO, Manifest.permission.POST_NOTIFICATIONS)
        assertTrue(VoiceControl.start(app, VoiceMode.Voice))
        assertEquals(VoiceMode.Voice.name, startedMode())
        assertTrue(follow("s1", "x"))
        assertNull(shadowOf(app).nextStartedService)
        assertEquals("s1", VoiceControl.followed.value?.sessionId)
    }

    /** A follow-only start not yet reported: the web's voice-off leaves it alone. */
    @Test fun stopVoiceRightAfterAFollowKeepsTheFollow() {
        assertTrue(follow("s1", "x"))
        assertEquals(VoiceMode.FollowOnly.name, startedMode())
        VoiceControl.stopVoice(app)
        assertNull(shadowOf(app).nextStoppedService)
        assertEquals("s1", VoiceControl.followed.value?.sessionId)
    }

    private fun startedMode(): String? = shadowOf(app).nextStartedService?.getStringExtra(VoiceService.EXTRA_MODE)

    @Test fun followWhileOffStartsFollowOnlyWithTheTitle() {
        assertTrue(follow("s1", "Fix the build"))
        val started = shadowOf(app).nextStartedService
        assertEquals(VoiceMode.FollowOnly.name, started.getStringExtra(VoiceService.EXTRA_MODE))
        assertEquals("Fix the build", started.getStringExtra(VoiceService.EXTRA_TITLE))
        val f = VoiceControl.followed.value!!
        assertEquals(listOf(origin, "s1", "Fix the build"), listOf(f.origin, f.sessionId, f.title))
    }

    @Test fun followWhileVoiceRunsAddsToItWithoutARestart() {
        VoiceControl.report(VoiceMode.Voice)
        assertTrue(follow("s1", "Fix the build"))
        assertNull(shadowOf(app).nextStartedService)
        assertEquals("s1", VoiceControl.followed.value?.sessionId)
    }

    @Test fun aNewFollowReplacesTheOldOne() {
        follow("s1", "One")
        VoiceControl.report(VoiceMode.FollowOnly)
        follow("s2", "Two")
        assertEquals("s2", VoiceControl.followed.value?.sessionId)
    }

    @Test fun aRefusedFollowStartLeavesNoFollow() {
        VoiceControl.foregroundStarter = { _, _ -> throw IllegalStateException("background") }
        assertFalse(follow("s1", "x"))
        assertNull(VoiceControl.followed.value)
    }

    @Test fun unfollowWhileVoiceIsOffStopsTheService() {
        follow("s1", "x")
        VoiceControl.report(VoiceMode.FollowOnly)
        VoiceControl.unfollow(app)
        assertNull(VoiceControl.followed.value)
        assertEquals(VoiceService::class.java.name, shadowOf(app).nextStoppedService?.component?.className)
    }

    @Test fun unfollowWhileVoiceRunsKeepsVoice() {
        VoiceControl.report(VoiceMode.Voice)
        follow("s1", "x")
        VoiceControl.unfollow(app)
        assertNull(VoiceControl.followed.value)
        assertNull(shadowOf(app).nextStoppedService)
    }

    @Test fun stoppingVoiceWhileFollowingDropsToFollowOnly() {
        VoiceControl.report(VoiceMode.Voice)
        follow("s1", "Fix the build")
        VoiceControl.stop(app)
        assertNull(shadowOf(app).nextStoppedService)
        assertEquals(VoiceMode.FollowOnly.name, startedMode())
        assertEquals("s1", VoiceControl.followed.value?.sessionId)
    }

    @Test fun stoppingFollowOnlyStopsEverything() {
        follow("s1", "x")
        shadowOf(app).nextStartedService
        VoiceControl.report(VoiceMode.FollowOnly)
        VoiceControl.stop(app)
        assertEquals(VoiceService::class.java.name, shadowOf(app).nextStoppedService?.component?.className)
    }

    /** The web's "Voice mode" off: turns the voice loop off, never a follow-only watch. */
    @Test fun stopVoiceLeavesAFollowOnlyWatchAlone() {
        follow("s1", "x")
        shadowOf(app).nextStartedService
        VoiceControl.report(VoiceMode.FollowOnly)
        VoiceControl.stopVoice(app)
        assertNull(shadowOf(app).nextStoppedService)
        assertNull(shadowOf(app).nextStartedService)
        assertEquals("s1", VoiceControl.followed.value?.sessionId)
    }

    @Test fun stopVoiceWhileFollowingDropsToFollowOnly() {
        VoiceControl.report(VoiceMode.Voice)
        follow("s1", "x")
        VoiceControl.stopVoice(app)
        assertNull(shadowOf(app).nextStoppedService)
        assertEquals(VoiceMode.FollowOnly.name, startedMode())
    }

    @Test fun stopVoiceWithoutAFollowStopsTheService() {
        VoiceControl.report(VoiceMode.Voice)
        VoiceControl.stopVoice(app)
        assertEquals(VoiceService::class.java.name, shadowOf(app).nextStoppedService?.component?.className)
    }

    @Test fun checkNeedsAnActiveServerAndItsToken() = runBlocking {
        assertEquals(VoiceControl.Ready.Refused(VoiceNotice.NoServer), VoiceControl.check(runtime))

        runtime.servers.add(origin, "Test")
        runtime.servers.setActive(origin)
        assertEquals(VoiceControl.Ready.Refused(VoiceNotice.SignIn), VoiceControl.check(runtime))

        runtime.tokens.put(origin, DeviceToken("dev1", "ccas2:secret"))
        assertEquals(VoiceControl.Ready.Go(origin), VoiceControl.check(runtime))
    }

    @Test fun supportReadsNativeAppVoiceWatch() = runBlocking {
        val server = MockWebServer()
        server.start()
        try {
            val o = server.url("/").toString().trimEnd('/')
            val tokens = TestTokenStores.create(File(tmp.root, "support.preferences_pb"))
            tokens.put(o, DeviceToken("dev1", "ccas2:secret"))
            val api = DeviceApi(DeviceAuth(tokens))

            server.enqueue(MockResponse().setBody("""{"nativeApp":{"apiLevel":1,"voiceWatch":true}}"""))
            assertEquals(VoiceSupport.Supported, VoiceControl.support(api, o))
            assertEquals("Bearer ccas2:secret", server.takeRequest().getHeader("Authorization"))

            server.enqueue(MockResponse().setBody("""{"nativeApp":{"apiLevel":1,"push":{"webpush":true}}}"""))
            assertEquals(VoiceSupport.ServerTooOld, VoiceControl.support(api, o))

            server.enqueue(MockResponse().setBody("""{"engines":{}}"""))
            assertEquals(VoiceSupport.ServerTooOld, VoiceControl.support(api, o))

            server.enqueue(MockResponse().setResponseCode(503))
            assertEquals(VoiceSupport.Unknown, VoiceControl.support(api, o))

            // A 401 is not this read's to act on: unknown, and the token stays.
            server.enqueue(MockResponse().setResponseCode(401))
            assertEquals(VoiceSupport.Unknown, VoiceControl.support(api, o))
            assertTrue(tokens.get(o) != null)
        } finally {
            server.shutdown()
        }
    }
}
