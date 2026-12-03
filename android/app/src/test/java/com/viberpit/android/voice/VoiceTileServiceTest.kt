package com.viberpit.android.voice

import android.app.Application
import android.content.Intent
import android.service.quicksettings.Tile
import androidx.test.core.app.ApplicationProvider
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.android.controller.ServiceController

@RunWith(RobolectricTestRunner::class)
class VoiceTileServiceTest {
    @get:Rule val tmp = TemporaryFolder()

    private val app: Application = ApplicationProvider.getApplicationContext()
    private val origin = "https://edge.tail1234.ts.net"
    private lateinit var runtime: FakeVoiceRuntime
    private lateinit var controller: ServiceController<VoiceTileService>
    private val opened = mutableListOf<Intent>()

    @Before fun setUp() {
        runtime = FakeVoiceRuntime(tmp.root)
        VoiceControl.runtime = { runtime }
        VoiceControl.report(VoiceMode.Off)
        VoiceTileService.forgetSupport()
        controller = Robolectric.buildService(VoiceTileService::class.java).create()
        controller.get().opener = { opened += it }
    }

    @After fun tearDown() {
        // Not controller.destroy(): Robolectric 4.16's TileService.onDestroy shadow cast fails.
        controller.get().onStopListening()
        VoiceControl.runtime = ::AndroidVoiceRuntime
        VoiceControl.report(VoiceMode.Off)
    }

    private val tile: Tile get() = controller.get().qsTile

    @Test fun tileStateFollowsVoiceControl() {
        runtime.signIn(origin)
        val service = controller.get()
        service.onStartListening()
        awaitMain { tile.state == Tile.STATE_INACTIVE }

        VoiceControl.report(VoiceMode.Voice)
        awaitMain { tile.state == Tile.STATE_ACTIVE }

        // Following a session with voice off is not "voice on".
        VoiceControl.report(VoiceMode.FollowOnly)
        awaitMain { tile.state == Tile.STATE_INACTIVE }

        VoiceControl.report(VoiceMode.Off)
        awaitMain { tile.state == Tile.STATE_INACTIVE }
        assertNull(tile.subtitle)
    }

    @Test fun clickWhileOffOpensTheStartActivity() {
        runtime.signIn(origin)
        controller.get().onClick()
        assertEquals(VoiceStartActivity::class.java.name, opened.single().component?.className)
        // The tile never starts the microphone service itself (API 34+ refuses it from a tile).
        assertNull(shadowOf(app).nextStartedService)
    }

    @Test fun clickWhileOnStopsVoice() {
        VoiceControl.report(VoiceMode.Voice)
        controller.get().onClick()
        assertTrue(opened.isEmpty())
        assertEquals(VoiceService::class.java.name, shadowOf(app).nextStoppedService?.component?.className)
    }

    @Test fun clickOnALockedPhoneUnlocksFirst() {
        shadowOf(controller.get()).setLocked(true)
        controller.get().onClick()
        // Robolectric's unlockAndRun runs the action once "unlocked".
        assertEquals(VoiceStartActivity::class.java.name, opened.single().component?.className)
    }

    @Test fun serverWithoutVoiceWatchMakesTheTileUnavailable() {
        runtime.signIn(origin)
        runtime.support = VoiceSupport.ServerTooOld
        controller.get().onStartListening()
        awaitMain { tile.state == Tile.STATE_UNAVAILABLE }
        assertEquals("Server update needed", tile.subtitle?.toString())

        controller.get().onClick()
        assertTrue(opened.isEmpty())
    }

    @Test fun lookIsPure() {
        assertEquals(VoiceTileService.Look(Tile.STATE_ACTIVE, null), VoiceTileService.look(VoiceMode.Voice, VoiceSupport.Supported))
        assertEquals(VoiceTileService.Look(Tile.STATE_INACTIVE, null), VoiceTileService.look(VoiceMode.Off, VoiceSupport.Unknown))
        assertEquals(
            VoiceTileService.Look(Tile.STATE_UNAVAILABLE, "Server update needed"),
            VoiceTileService.look(VoiceMode.Off, VoiceSupport.ServerTooOld),
        )
        // Voice already on stays stoppable from the tile.
        assertEquals(VoiceTileService.Look(Tile.STATE_ACTIVE, null), VoiceTileService.look(VoiceMode.Voice, VoiceSupport.ServerTooOld))
    }
}
