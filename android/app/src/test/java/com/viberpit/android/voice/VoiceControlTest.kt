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
    }

    @After fun tearDown() {
        VoiceControl.runtime = ::AndroidVoiceRuntime
        VoiceControl.foregroundStarter = VoiceControl.defaultForegroundStarter
        VoiceControl.report(VoiceMode.Off)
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
