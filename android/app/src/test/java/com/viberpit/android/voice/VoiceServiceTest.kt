package com.viberpit.android.voice

import android.Manifest
import android.app.Application
import android.app.Notification
import android.app.NotificationManager
import android.content.ComponentName
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.view.KeyEvent
import androidx.test.core.app.ApplicationProvider
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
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
import org.w3c.dom.Element
import javax.xml.parsers.DocumentBuilderFactory

@RunWith(RobolectricTestRunner::class)
class VoiceServiceTest {
    @get:Rule val tmp = TemporaryFolder()

    private val app: Application = ApplicationProvider.getApplicationContext()
    private val manager = app.getSystemService(NotificationManager::class.java)
    private val origin = "https://edge.tail1234.ts.net"
    private lateinit var runtime: FakeVoiceRuntime
    private val controllers = mutableListOf<ServiceController<VoiceService>>()

    @Before fun setUp() {
        runtime = FakeVoiceRuntime(tmp.root)
        VoiceControl.runtime = { runtime }
        VoiceControl.report(VoiceMode.Off)
        VoiceControl.setFollowForTests(null)
        manager.cancelAll()
        shadowOf(app).grantPermissions(Manifest.permission.RECORD_AUDIO, Manifest.permission.POST_NOTIFICATIONS)
    }

    @After fun tearDown() {
        controllers.forEach { runCatching { it.destroy() } }
        VoiceControl.runtime = ::AndroidVoiceRuntime
        VoiceControl.report(VoiceMode.Off)
        VoiceControl.setFollowForTests(null)
    }

    private fun start(mode: VoiceMode, title: String? = null): VoiceService {
        val intent = VoiceService.startIntent(app, mode, title)
        val controller = Robolectric.buildService(VoiceService::class.java, intent).create().startCommand(0, 1)
        controllers += controller
        return controller.get()
    }

    private fun text(n: Notification?): String? = n?.extras?.getCharSequence(Notification.EXTRA_TITLE)?.toString()

    private fun posted(): Notification? = shadowOf(manager).getNotification(VoiceService.NOTIFICATION_ID)

    @Test fun voiceRunsInTheForegroundOnTheVoiceChannelWithAnImmutableStop() {
        runtime.signIn(origin)
        val service = start(VoiceMode.Voice)
        val shadow = shadowOf(service)

        val n = shadow.lastForegroundNotification
        assertNotNull(n)
        assertEquals("voice", n.channelId)
        assertEquals(VoiceService.LISTENING, text(n))
        assertTrue(n.flags and Notification.FLAG_ONGOING_EVENT != 0)
        assertEquals(
            ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE or ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE,
            service.foregroundServiceType,
        )

        val stop = n.actions.single { it.title.toString() == "Stop" }.actionIntent
        assertTrue(stop.isImmutable)
        val target = shadowOf(stop).savedIntent.component!!
        assertEquals(VoiceStopReceiver::class.java.name, target.className)
        assertFalse(app.packageManager.getReceiverInfo(target, 0).exported)
        val tap = n.contentIntent
        assertTrue(tap.isImmutable)

        awaitMain { VoiceControl.mode.value == VoiceMode.Voice && runtime.sessions.size == 1 }
        assertEquals(1, runtime.framesOpened)
    }

    @Test fun theStopActionStopsTheService() {
        runtime.signIn(origin)
        val service = start(VoiceMode.Voice)
        val stop = shadowOf(service).lastForegroundNotification.actions.single { it.title.toString() == "Stop" }.actionIntent
        val intent = shadowOf(stop).savedIntent
        VoiceStopReceiver().onReceive(app, intent)
        assertEquals(VoiceService::class.java.name, shadowOf(app).nextStoppedService?.component?.className)
    }

    @Test fun followOnlyUsesSpecialUseAloneAndNoVoiceLoop() {
        runtime.signIn(origin)
        val service = start(VoiceMode.FollowOnly, "Fix the build")
        val shadow = shadowOf(service)
        assertEquals("Following Fix the build", text(shadow.lastForegroundNotification))
        assertEquals(ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE, service.foregroundServiceType)
        awaitMain { VoiceControl.mode.value == VoiceMode.FollowOnly && runtime.framesOpened == 1 }
        assertTrue(runtime.sessions.isEmpty())
        assertNull(service.mediaSession)
    }

    @Test fun removingTheActiveServerStopsTheService() {
        runtime.signIn(origin)
        val service = start(VoiceMode.Voice)
        awaitMain { VoiceControl.mode.value == VoiceMode.Voice }

        runBlocking { runtime.servers.remove(origin) }

        awaitMain { shadowOf(service).isStoppedBySelf }
        assertEquals(VoiceMode.Off, VoiceControl.mode.value)
        assertTrue(shadowOf(service).isForegroundStopped)
    }

    @Test fun switchingTheActiveServerStopsTheService() {
        runtime.signIn(origin)
        runtime.signIn("https://other.tail1234.ts.net", active = false)
        val service = start(VoiceMode.Voice)
        awaitMain { VoiceControl.mode.value == VoiceMode.Voice }

        runBlocking { runtime.servers.setActive("https://other.tail1234.ts.net") }

        awaitMain { shadowOf(service).isStoppedBySelf }
    }

    @Test fun signedOutStopsAndPostsTheSignInCopy() {
        runtime.signIn(origin)
        val service = start(VoiceMode.Voice)
        awaitMain { runtime.sessions.size == 1 }

        runtime.watch.trySend(WatchFrame.SignedOut)
        runtime.watch.close()

        awaitMain { shadowOf(service).isStoppedBySelf }
        assertEquals("Sign in to ViberPit to use voice", text(posted()))
        assertTrue(posted()!!.contentIntent.isImmutable)
        assertEquals(VoiceMode.Off, VoiceControl.mode.value)
        awaitMain { runtime.sessions.single().closed }
    }

    @Test fun signedOutInFollowOnlyAlsoStops() {
        runtime.signIn(origin)
        val service = start(VoiceMode.FollowOnly, "x")
        awaitMain { runtime.framesOpened == 1 }
        runtime.watch.trySend(WatchFrame.SignedOut)
        runtime.watch.close()
        awaitMain { shadowOf(service).isStoppedBySelf }
        assertEquals(VoiceService.notice(VoiceNotice.SignIn), text(posted()))
    }

    @Test fun anEndedWatchStopsWithAClearNotice() {
        runtime.signIn(origin)
        val service = start(VoiceMode.Voice)
        awaitMain { runtime.sessions.size == 1 }
        runtime.watch.close()
        awaitMain { shadowOf(service).isStoppedBySelf }
        assertEquals(VoiceService.notice(VoiceNotice.Disconnected), text(posted()))
    }

    @Test fun aFailingRunStopsWithTheDisconnectedNotice() {
        runtime.signIn(origin)
        runtime.supportFails = IllegalStateException("boom")
        val service = start(VoiceMode.Voice)
        awaitMain { shadowOf(service).isStoppedBySelf }
        assertEquals(VoiceService.notice(VoiceNotice.Disconnected), text(posted()))
    }

    /** A failure reported for a run that a newer start already replaced must not end the new run. */
    @Test fun aStaleRunFailureDoesNotEndTheNewerRun() {
        runtime.signIn(origin)
        val service = start(VoiceMode.Voice)
        awaitMain { VoiceControl.mode.value == VoiceMode.Voice }
        val old = service.currentRun
        assertNotNull(old)

        service.onStartCommand(VoiceService.startIntent(app, VoiceMode.FollowOnly, "x"), 0, 2)
        awaitMain { VoiceControl.mode.value == VoiceMode.FollowOnly }
        val current = service.currentRun
        assertTrue(old !== current)

        service.onRunFailed(old)
        shadowOf(android.os.Looper.getMainLooper()).idle()
        assertFalse(shadowOf(service).isStoppedBySelf)
        assertEquals(VoiceMode.FollowOnly, VoiceControl.mode.value)

        service.onRunFailed(current)
        awaitMain { shadowOf(service).isStoppedBySelf }
        assertEquals(VoiceService.notice(VoiceNotice.Disconnected), text(posted()))
    }

    /** "Stop" heard by the loop while a session is followed ends voice, not the follow. */
    @Test fun aStoppedVoiceLoopWhileFollowingDropsToFollowOnly() {
        runtime.signIn(origin)
        val service = start(VoiceMode.Voice)
        awaitMain { runtime.sessions.size == 1 && VoiceControl.mode.value == VoiceMode.Voice }
        VoiceControl.setFollowForTests(Followed(origin, "s1", "Fix the build", 1L))

        runtime.sessions.single().stop.complete(Unit)

        awaitMain { VoiceControl.mode.value == VoiceMode.FollowOnly }
        assertFalse(shadowOf(service).isStoppedBySelf)
        assertEquals("Following Fix the build", text(shadowOf(service).lastForegroundNotification))
        assertEquals(ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE, service.foregroundServiceType)
        assertNull(service.mediaSession)
        assertTrue(runtime.sessions.single().closed)
    }

    /** The progress consumer shares the run's one socket, sees the first snapshot, and a switch never doubles it. */
    @Test fun aConsumerSharesTheRunsOneWatchAcrossVoiceToFollowOnly() {
        runtime.signIn(origin)
        runtime.withConsumer = true
        start(VoiceMode.Voice)
        awaitMain { runtime.sessions.size == 1 && VoiceControl.mode.value == VoiceMode.Voice }
        val snapshot = WatchFrame.Snapshot(listOf(SessionPhase("s1", "running", Phase.Working)))
        runtime.watch.trySend(snapshot)
        awaitMain { runtime.consumed.isNotEmpty() }
        assertEquals(snapshot, runtime.consumed.first())
        assertEquals(1, runtime.framesOpened)

        VoiceControl.setFollowForTests(Followed(origin, "s1", "Fix the build", 1L))
        runtime.sessions.single().stop.complete(Unit)
        awaitMain { VoiceControl.mode.value == VoiceMode.FollowOnly && runtime.framesOpened == 2 && runtime.liveWatches.get() == 1 }
        assertEquals(1, runtime.maxLiveWatches.get())
        runtime.watch.trySend(WatchFrame.Status(SessionPhase("s1", "running", Phase.Other)))
        awaitMain { runtime.consumed.size == 2 }
    }

    @Test fun aStoppedVoiceLoopWithoutAFollowStopsTheService() {
        runtime.signIn(origin)
        val service = start(VoiceMode.Voice)
        awaitMain { runtime.sessions.size == 1 }
        runtime.sessions.single().stop.complete(Unit)
        awaitMain { shadowOf(service).isStoppedBySelf }
    }

    /** The service going away ends the follow and takes its ongoing progress line with it. */
    @Test fun destroyEndsTheFollowAndRemovesItsProgress() {
        runtime.signIn(origin)
        val f = Followed(origin, "s1", "x", 1L)
        VoiceControl.setFollowForTests(f)
        start(VoiceMode.FollowOnly, "x")
        ProgressNotifier(app).update(f, WatchFrame.Status(SessionPhase("s1", "running", Phase.Working)))
        val tag = ProgressNotifier.tag("s1")
        assertNotNull(shadowOf(manager).getNotification(tag, com.viberpit.android.push.NotificationRenderer.idFor(tag)))

        controllers.single().destroy()
        controllers.clear()

        assertNull(VoiceControl.followed.value)
        assertNull(shadowOf(manager).getNotification(tag, com.viberpit.android.push.NotificationRenderer.idFor(tag)))
    }

    @Test fun noActiveServerDoesNotStartAndSaysWhy() {
        val service = start(VoiceMode.Voice)
        awaitMain { shadowOf(service).isStoppedBySelf }
        assertEquals(VoiceService.notice(VoiceNotice.NoServer), text(posted()))
        assertEquals(0, runtime.framesOpened)
        assertEquals(VoiceMode.Off, VoiceControl.mode.value)
    }

    @Test fun noDeviceTokenDoesNotStartAndSaysWhy() {
        runBlocking {
            runtime.servers.add(origin, "Test")
            runtime.servers.setActive(origin)
        }
        val service = start(VoiceMode.Voice)
        awaitMain { shadowOf(service).isStoppedBySelf }
        assertEquals("Sign in to ViberPit to use voice", text(posted()))
        assertEquals(0, runtime.framesOpened)
    }

    @Test fun aServerWithoutVoiceWatchDoesNotStart() {
        runtime.signIn(origin)
        runtime.support = VoiceSupport.ServerTooOld
        val service = start(VoiceMode.Voice)
        awaitMain { shadowOf(service).isStoppedBySelf }
        assertEquals(VoiceService.notice(VoiceNotice.ServerTooOld), text(posted()))
        assertEquals(0, runtime.framesOpened)
    }

    @Test fun voiceWithoutTheMicrophoneNeverTakesTheMicrophoneType() {
        runtime.signIn(origin)
        shadowOf(app).denyPermissions(Manifest.permission.RECORD_AUDIO)
        val service = start(VoiceMode.Voice)
        assertEquals(ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE, service.foregroundServiceType)
        awaitMain { shadowOf(service).isStoppedBySelf }
        assertEquals(VoiceService.notice(VoiceNotice.Permissions), text(posted()))
        assertEquals(0, runtime.framesOpened)
    }

    @Test fun aMediaButtonReachesPushToTalk() {
        runtime.signIn(origin)
        val service = start(VoiceMode.Voice)
        awaitMain { runtime.sessions.size == 1 && service.mediaSession != null }
        val session = runtime.sessions.single()

        fun press(code: Int, action: Int) = service.headset.onMediaButtonEvent(
            Intent(Intent.ACTION_MEDIA_BUTTON).putExtra(Intent.EXTRA_KEY_EVENT, KeyEvent(action, code)),
        )

        assertTrue(press(KeyEvent.KEYCODE_HEADSETHOOK, KeyEvent.ACTION_DOWN))
        assertTrue(press(KeyEvent.KEYCODE_HEADSETHOOK, KeyEvent.ACTION_UP))
        assertEquals(1, session.pushes)
        assertTrue(press(KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE, KeyEvent.ACTION_DOWN))
        assertEquals(2, session.pushes)
        // A key repeat (held button) is one press, not many.
        assertTrue(
            service.headset.onMediaButtonEvent(
                Intent(Intent.ACTION_MEDIA_BUTTON)
                    .putExtra(Intent.EXTRA_KEY_EVENT, KeyEvent(0, 0, KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_HEADSETHOOK, 1)),
            ),
        )
        assertEquals(2, session.pushes)
        // Not ours: volume, and an intent with no key at all.
        assertFalse(press(KeyEvent.KEYCODE_VOLUME_UP, KeyEvent.ACTION_DOWN))
        assertFalse(service.headset.onMediaButtonEvent(Intent(Intent.ACTION_MEDIA_BUTTON)))
        assertEquals(2, session.pushes)
        assertTrue(service.mediaSession!!.isActive)
    }

    /** Nothing to talk back to: play/pause goes on to the user's music app instead of being swallowed. */
    @Test fun aMediaButtonWithNothingToTalkBackToIsLetThrough() {
        runtime.signIn(origin)
        val service = start(VoiceMode.Voice)
        awaitMain { runtime.sessions.size == 1 && service.mediaSession != null }
        val session = runtime.sessions.single()
        session.target = false

        fun press(code: Int) = service.headset.onMediaButtonEvent(
            Intent(Intent.ACTION_MEDIA_BUTTON).putExtra(Intent.EXTRA_KEY_EVENT, KeyEvent(KeyEvent.ACTION_DOWN, code)),
        )

        assertFalse(press(KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE))
        assertFalse(press(KeyEvent.KEYCODE_HEADSETHOOK))
        assertEquals(0, session.pushes)

        session.target = true
        assertTrue(press(KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE))
        assertEquals(1, session.pushes)
    }

    @Test fun aLoopThatGaveUpOnRecognitionStopsWithANotice() {
        runtime.signIn(origin)
        val service = start(VoiceMode.Voice)
        awaitMain { runtime.sessions.size == 1 }
        runtime.sessions.single().end.complete(VoiceLoop.End.RecognitionFailing)
        awaitMain { shadowOf(service).isStoppedBySelf }
        assertEquals("Voice stopped: speech recognition isn't working on this phone.", text(posted()))
        assertEquals(VoiceService.notice(VoiceNotice.RecognitionFailing), text(posted()))
        assertEquals("voice", posted()!!.channelId)
        assertTrue(posted()!!.contentIntent.isImmutable)
        assertEquals(VoiceMode.Off, VoiceControl.mode.value)
    }

    @Test fun destroyReleasesTheMediaSessionAndReportsOff() {
        runtime.signIn(origin)
        val service = start(VoiceMode.Voice)
        awaitMain { service.mediaSession != null }
        controllers.single().destroy()
        controllers.clear()
        assertNull(service.mediaSession)
        assertEquals(VoiceMode.Off, VoiceControl.mode.value)
    }

    /** The merged manifest exports nothing new but the tile (behind the bind permission). */
    @Test fun manifestExportsOnlyTheTileAndTheLauncher() {
        val manifest = javaClass.classLoader!!.getResourceAsStream("merged-AndroidManifest.xml")
        assertNotNull("merged manifest missing from the test classpath (copyDebugMergedManifest task)", manifest)
        val doc = DocumentBuilderFactory.newInstance().apply { isNamespaceAware = true }.newDocumentBuilder().parse(manifest)
        val ns = "http://schemas.android.com/apk/res/android"
        val pkg = "com.viberpit.android"
        val application = doc.documentElement.getElementsByTagName("application").item(0) as Element
        val components = mutableMapOf<String, Element>()
        val children = application.childNodes
        for (i in 0 until children.length) {
            val e = children.item(i) as? Element ?: continue
            if (e.tagName !in setOf("activity", "activity-alias", "service", "receiver", "provider")) continue
            val name = e.getAttributeNS(ns, "name").let { if (it.startsWith(".")) pkg + it else it }
            components[name] = e
        }
        val exported = components.filterValues { it.getAttributeNS(ns, "exported") == "true" }.keys
        assertEquals(
            setOf(
                "com.viberpit.android.web.WebHostActivity",
                "com.viberpit.android.voice.VoiceTileService",
                // The picker, for the viberpit://connect link only (pinned in MainActivityConnectTest).
                "com.viberpit.android.MainActivity",
                // The share target: untrusted input, validated by ShareIntake (see ShareActivityTest).
                "com.viberpit.android.share.ShareActivity",
                // The widget provider: the platform requires it exported for APPWIDGET_UPDATE (pinned below).
                "com.viberpit.android.widget.ViberPitWidgetReceiver",
                // Libraries, unchanged by this app: UnifiedPush's distributor entry points and
                // the profile installer (behind android.permission.DUMP).
                "org.unifiedpush.android.connector.internal.RaiseToForegroundService",
                "org.unifiedpush.android.connector.internal.MessagingReceiverImpl",
                "androidx.profileinstaller.ProfileInstallReceiver",
                // Glance and WorkManager (Plan 4 widget), each bound only by the system (pinned below).
                "androidx.glance.appwidget.GlanceRemoteViewsService",
                "androidx.work.impl.background.systemjob.SystemJobService",
                "androidx.work.impl.diagnostics.DiagnosticsReceiver",
            ),
            exported,
        )
        for ((name, permission) in mapOf(
            "androidx.glance.appwidget.GlanceRemoteViewsService" to "android.permission.BIND_REMOTEVIEWS",
            "androidx.work.impl.background.systemjob.SystemJobService" to "android.permission.BIND_JOB_SERVICE",
            "androidx.work.impl.diagnostics.DiagnosticsReceiver" to "android.permission.DUMP",
            "androidx.profileinstaller.ProfileInstallReceiver" to "android.permission.DUMP",
        )) {
            assertEquals(name, permission, components.getValue(name).getAttributeNS(ns, "permission"))
        }
        // The widget provider accepts exactly the one action, and points at its provider info.
        val widget = components.getValue("com.viberpit.android.widget.ViberPitWidgetReceiver")
        val actions = widget.getElementsByTagName("action").let { a -> (0 until a.length).map { (a.item(it) as Element).getAttributeNS(ns, "name") } }
        assertEquals(listOf("android.appwidget.action.APPWIDGET_UPDATE"), actions)
        val meta = widget.getElementsByTagName("meta-data").item(0) as Element
        assertEquals("android.appwidget.provider", meta.getAttributeNS(ns, "name"))
        val tile = components.getValue("com.viberpit.android.voice.VoiceTileService")
        assertEquals("android.permission.BIND_QUICK_SETTINGS_TILE", tile.getAttributeNS(ns, "permission"))

        for (name in listOf("VoiceService", "VoiceStopReceiver", "VoiceStartActivity")) {
            val e = components.getValue("com.viberpit.android.voice.$name")
            assertEquals(name, "false", e.getAttributeNS(ns, "exported"))
        }
        val starter = components.getValue("com.viberpit.android.voice.VoiceStartActivity")
        assertEquals("true", starter.getAttributeNS(ns, "excludeFromRecents"))
        val service = components.getValue("com.viberpit.android.voice.VoiceService")
        assertEquals("microphone|specialUse", service.getAttributeNS(ns, "foregroundServiceType"))

        val permissions = (0 until doc.documentElement.getElementsByTagName("uses-permission").length).map {
            (doc.documentElement.getElementsByTagName("uses-permission").item(it) as Element).getAttributeNS(ns, "name")
        }
        assertTrue(
            permissions.containsAll(
                listOf(
                    "android.permission.FOREGROUND_SERVICE",
                    "android.permission.FOREGROUND_SERVICE_MICROPHONE",
                    "android.permission.FOREGROUND_SERVICE_SPECIAL_USE",
                ),
            ),
        )
        // The installed package agrees: the tile's bind permission is what the system checks.
        val info = app.packageManager.getServiceInfo(ComponentName(app, VoiceTileService::class.java), PackageManager.GET_META_DATA)
        assertEquals("android.permission.BIND_QUICK_SETTINGS_TILE", info.permission)
    }
}
