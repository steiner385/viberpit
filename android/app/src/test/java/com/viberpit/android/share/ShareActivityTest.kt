package com.viberpit.android.share

import android.app.Application
import android.content.ComponentName
import android.content.Intent
import android.content.pm.ActivityInfo
import android.content.pm.PackageManager
import android.net.Uri
import androidx.test.core.app.ApplicationProvider
import com.viberpit.android.MainActivity
import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TestTokenStores
import com.viberpit.android.server.ServerStore
import com.viberpit.android.voice.awaitMain
import com.viberpit.android.web.WebHostActivity
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertEquals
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
import org.robolectric.shadows.ShadowToast
import java.io.ByteArrayInputStream
import java.io.File
import java.util.UUID

@RunWith(RobolectricTestRunner::class)
class ShareActivityTest {
    @get:Rule val tmp = TemporaryFolder()

    private val app: Application = ApplicationProvider.getApplicationContext()
    private val origin = "https://edge.tail1234.ts.net"
    private val photo = Uri.parse("content://com.example.gallery/photos/1")
    private val page = Uri.parse("content://com.example.gallery/photos/2")
    private val png = ByteArray(64) { if (it < 8) PNG[it] else 1 }

    private inner class FakeRuntime : ShareRuntime {
        override val tokens: DeviceTokenStore = TestTokenStores.create(File(tmp.root, "t-${UUID.randomUUID()}.preferences_pb"))
        override val servers: ServerStore = ServerStore.create(File(tmp.root, "s-${UUID.randomUUID()}.preferences_pb"), tokens)
        override val inbox = FileShareInbox(tmp.newFolder())
        var takesShares: Boolean? = true
        var asked = 0
        var askedOn: Thread? = null

        override suspend fun serverTakesShares(origin: String): Boolean? {
            asked++
            askedOn = Thread.currentThread()
            return takesShares
        }

        fun server(signedIn: Boolean) = runBlocking {
            servers.add(origin, "Edge")
            servers.setActive(origin)
            if (signedIn) tokens.put(origin, DeviceToken("dev1", "ccas2:secret"))
        }
    }

    private lateinit var runtime: FakeRuntime

    @Before fun setUp() {
        runtime = FakeRuntime()
        ShareActivity.runtime = { runtime }
        shadowOf(app.contentResolver).registerInputStream(photo, ByteArrayInputStream(png))
        shadowOf(app.contentResolver).registerInputStream(page, ByteArrayInputStream("<html>".toByteArray()))
    }

    @After fun tearDown() {
        ShareActivity.runtime = ShareActivity.defaultRuntime
    }

    private fun launch(intent: Intent): ShareActivity {
        val activity = Robolectric.buildActivity(ShareActivity::class.java, intent).setup().get()
        awaitMain { activity.isFinishing }
        return activity
    }

    private fun shareImage(vararg uris: Uri) = if (uris.size == 1) {
        Intent(Intent.ACTION_SEND).setType("image/png").putExtra(Intent.EXTRA_STREAM, uris[0])
    } else {
        Intent(Intent.ACTION_SEND_MULTIPLE).setType("image/*").putParcelableArrayListExtra(Intent.EXTRA_STREAM, ArrayList(uris.toList()))
    }

    private fun stored(): PendingShare? = runBlocking { runtime.inbox.pending(origin) }

    @Test fun noServerOpensThePickerAndStoresNothing() {
        val activity = launch(shareImage(photo))
        assertEquals("Choose a ViberPit server in the app first.", ShadowToast.getTextOfLatestToast())
        val started = shadowOf(activity).nextStartedActivity
        assertEquals(ComponentName(app, MainActivity::class.java), started.component)
        assertNull(stored())
        assertEquals(0, runtime.asked)
    }

    @Test fun signedOutStoresNothing() {
        runtime.server(signedIn = false)
        val activity = launch(shareImage(photo))
        assertEquals("Open ViberPit and sign in first.", ShadowToast.getTextOfLatestToast())
        assertNull(shadowOf(activity).nextStartedActivity)
        assertNull(stored())
        assertEquals(0, runtime.asked)
    }

    @Test fun aServerWithoutShareStoresNothing() {
        runtime.server(signedIn = true)
        runtime.takesShares = false
        val activity = launch(shareImage(photo))
        assertEquals("Update ViberPit on edge.tail1234.ts.net to share into it.", ShadowToast.getTextOfLatestToast())
        assertNull(shadowOf(activity).nextStartedActivity)
        assertNull(stored())
    }

    @Test fun successOpensTheAppWithNoExtras() {
        runtime.server(signedIn = true)
        val activity = launch(shareImage(photo))
        val share = checkNotNull(stored())
        assertEquals(listOf(SharedFile("shared-1.png", "image/png", png.size.toLong())), share.files)
        val started = shadowOf(activity).nextStartedActivity
        assertEquals(ComponentName(app, WebHostActivity::class.java), started.component)
        assertNull(started.extras)
        assertNull(started.data)
        val flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
        assertEquals(flags, started.flags and flags)
        assertTrue(activity.isFinishing)
        assertNull(ShadowToast.getTextOfLatestToast())
    }

    /** Token lookups (Keystore) and the config read run off the main thread. */
    @Test fun theChecksRunOffTheMainThread() {
        runtime.server(signedIn = true)
        launch(shareImage(photo))
        assertNotNull(runtime.askedOn)
        assertTrue(runtime.askedOn !== android.os.Looper.getMainLooper().thread)
    }

    @Test fun anUnknownServerAnswerStillShares() {
        runtime.server(signedIn = true)
        runtime.takesShares = null
        launch(Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, "a link"))
        assertEquals("a link", stored()?.text)
    }

    @Test fun skippedItemsAreSummedIntoOneToast() {
        runtime.server(signedIn = true)
        launch(shareImage(photo, page))
        assertEquals("1 item couldn't be shared: only images up to 10 MB.", ShadowToast.getTextOfLatestToast())
        assertEquals(1, stored()?.files?.size)
    }

    @Test fun nothingUsableOpensNothing() {
        runtime.server(signedIn = true)
        val activity = launch(shareImage(page))
        assertEquals("1 item couldn't be shared: only images up to 10 MB.", ShadowToast.getTextOfLatestToast())
        assertNull(shadowOf(activity).nextStartedActivity)
        assertNull(stored())
    }

    @Test fun aRefusedIntakeNeverReachesTheStores() {
        runtime.server(signedIn = true)
        val activity = launch(Intent(Intent.ACTION_SEND).putExtra(Intent.EXTRA_STREAM, Uri.parse("file:///data/data/x/secret.png")))
        assertEquals("ViberPit can't take that share.", ShadowToast.getTextOfLatestToast())
        assertNull(shadowOf(activity).nextStartedActivity)
        assertEquals(0, runtime.asked)
        assertNull(stored())
    }

    @Test fun tooManyImagesSaysTheLimit() {
        runtime.server(signedIn = true)
        launch(shareImage(*(1..6).map { Uri.parse("content://com.example.gallery/photos/x$it") }.toTypedArray()))
        assertEquals("Share up to 5 images at a time.", ShadowToast.getTextOfLatestToast())
        assertNull(stored())
    }

    @Test fun theManifestEntryIsATranslucentNoHistoryShareTarget() {
        val info = app.packageManager.getActivityInfo(ComponentName(app, ShareActivity::class.java), 0)
        assertTrue(info.exported)
        assertEquals("", info.taskAffinity ?: "")
        assertTrue(info.flags and ActivityInfo.FLAG_EXCLUDE_FROM_RECENTS != 0)
        assertTrue(info.flags and ActivityInfo.FLAG_NO_HISTORY != 0)
        fun handles(intent: Intent) = app.packageManager.queryIntentActivities(intent, PackageManager.MATCH_DEFAULT_ONLY)
            .any { it.activityInfo.name == ShareActivity::class.java.name }
        assertTrue(handles(Intent(Intent.ACTION_SEND).setType("text/plain")))
        assertTrue(handles(Intent(Intent.ACTION_SEND).setType("image/png")))
        assertTrue(handles(Intent(Intent.ACTION_SEND_MULTIPLE).setType("image/jpeg")))
        assertTrue(!handles(Intent(Intent.ACTION_SEND).setType("application/vnd.android.package-archive")))
        assertTrue(!handles(Intent(Intent.ACTION_SEND_MULTIPLE).setType("text/plain")))
    }

    private companion object {
        val PNG = byteArrayOf(0x89.toByte(), 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A)
    }
}
