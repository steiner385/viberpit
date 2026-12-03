package com.viberpit.android

import android.app.Application
import android.content.ComponentName
import android.content.Intent
import android.net.Uri
import androidx.test.core.app.ApplicationProvider
import com.viberpit.android.auth.TestTokenStores
import com.viberpit.android.server.SavedServer
import com.viberpit.android.server.ServerProbe.ProbeResult
import com.viberpit.android.server.ServerStore
import com.viberpit.android.ui.LinkPrompt
import com.viberpit.android.voice.awaitMain
import com.viberpit.android.web.WebHostActivity
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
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
import android.os.Looper
import java.time.Duration
import org.w3c.dom.Element
import java.io.File
import java.util.UUID
import javax.xml.parsers.DocumentBuilderFactory

/** Review Focus 5: a `viberpit://connect` link saves nothing and switches nothing without "Add". */
@RunWith(RobolectricTestRunner::class)
class MainActivityConnectTest {
    @get:Rule val tmp = TemporaryFolder()

    private val app: Application = ApplicationProvider.getApplicationContext()
    private val current = "https://edge.tail1234.ts.net"
    private val linked = "https://other.tail1234.ts.net"

    private inner class FakeRuntime : PickerRuntime {
        override val servers: ServerStore = ServerStore.create(
            File(tmp.root, "s-${UUID.randomUUID()}.preferences_pb"),
            TestTokenStores.create(File(tmp.root, "t-${UUID.randomUUID()}.preferences_pb")),
        )
        var result: ProbeResult = ProbeResult.Ok(apiLevel = 1, deviceTokens = true)
        val probed = mutableListOf<String>()

        override fun probe(origin: String): ProbeResult {
            probed += origin
            return result
        }
    }

    private lateinit var runtime: FakeRuntime

    @Before fun setUp() {
        runtime = FakeRuntime()
        MainActivity.runtime = { runtime }
    }

    @After fun tearDown() {
        MainActivity.runtime = MainActivity.defaultRuntime
    }

    private fun activeServer() = runBlocking {
        runtime.servers.add(current, "Edge")
        runtime.servers.setActive(current)
    }

    private fun view(server: String) = Intent(Intent.ACTION_VIEW, Uri.parse("viberpit://connect?server=${Uri.encode(server)}"))

    private fun launch(intent: Intent): MainActivity = Robolectric.buildActivity(MainActivity::class.java, intent).setup().get()

    /** Runs the main looper while real time passes for the DataStore reads on IO. A negative wait lasts the full [ms]. */
    private fun frames(until: () -> Boolean, ms: Long) {
        repeat((ms / 20).toInt()) {
            shadowOf(Looper.getMainLooper()).idleFor(Duration.ofMillis(20))
            if (until()) return
            Thread.sleep(20)
        }
    }

    private fun startedHost(activity: MainActivity, ms: Long = 5_000): ComponentName? {
        frames(until = { activity.isFinishing }, ms)
        return shadowOf(activity).nextStartedActivity?.component
    }

    private fun saved(): List<SavedServer> = runBlocking { runtime.servers.servers.first() }

    private fun active(): String? = runBlocking { runtime.servers.active.first()?.origin }

    @Test fun aLinkWhileAnotherServerIsActiveAsksAndChangesNothing() {
        activeServer()
        val activity = launch(view(linked))
        assertEquals(LinkPrompt.Confirm(linked), activity.linkPrompt)
        // The picker stays up for the question: no hand-over to the active server yet.
        assertNull(startedHost(activity, ms = 1_500))
        assertEquals(listOf(SavedServer(current, "Edge")), saved())
        assertEquals(current, active())
        assertTrue(runtime.probed.isEmpty())
    }

    @Test fun addSavesTheServerButKeepsTheActiveOne() {
        activeServer()
        val activity = launch(view(linked))
        activity.confirmLink()
        awaitMain { activity.linkPrompt == null }
        assertEquals(listOf(linked), runtime.probed)
        assertEquals(listOf(current, linked), saved().map { it.origin })
        assertEquals(current, active())
        // Done: back to the server the user was on.
        assertEquals(ComponentName(app, WebHostActivity::class.java), startedHost(activity))
    }

    @Test fun addMakesTheFirstServerActive() {
        val activity = launch(view(linked))
        assertEquals(LinkPrompt.Confirm(linked), activity.linkPrompt)
        activity.confirmLink()
        awaitMain { activity.linkPrompt == null }
        assertEquals(listOf(linked), saved().map { it.origin })
        awaitMain { active() == linked }
    }

    @Test fun cancelChangesNothing() {
        activeServer()
        val activity = launch(view(linked))
        activity.dismissLink()
        assertNull(activity.linkPrompt)
        assertEquals(listOf(current), saved().map { it.origin })
        assertEquals(current, active())
        assertTrue(runtime.probed.isEmpty())
    }

    @Test fun aServerThatIsNotViberPitIsNotSaved() {
        activeServer()
        runtime.result = ProbeResult.NotViberPit
        val activity = launch(view(linked))
        activity.confirmLink()
        awaitMain { (activity.linkPrompt as? LinkPrompt.Confirm)?.error != null }
        assertEquals(
            "That address responded, but it is not a ViberPit server.",
            (activity.linkPrompt as LinkPrompt.Confirm).error,
        )
        assertEquals(listOf(current), saved().map { it.origin })
        assertEquals(current, active())
    }

    @Test fun aRefusedLinkShowsTheNormalizersMessageAndChangesNothing() {
        activeServer()
        val activity = launch(view("http://evil.example"))
        val prompt = activity.linkPrompt as LinkPrompt.Refused
        assertTrue(prompt.message, prompt.message.startsWith("http:// is only allowed for Tailscale addresses"))
        activity.confirmLink()
        assertEquals(prompt, activity.linkPrompt)
        assertTrue(runtime.probed.isEmpty())
        assertEquals(listOf(current), saved().map { it.origin })
        assertEquals(current, active())
    }

    @Test fun anIntentThatIsNotAViewIgnoresItsData() {
        activeServer()
        val activity = launch(view(linked).setAction(Intent.ACTION_MAIN))
        assertNull(activity.linkPrompt)
        assertEquals(ComponentName(app, WebHostActivity::class.java), startedHost(activity))
    }

    /** The one new exported entry point: exactly VIEW + BROWSABLE for viberpit://connect, nothing else. */
    @Test fun theManifestExposesOnlyTheConnectLink() {
        val manifest = javaClass.classLoader!!.getResourceAsStream("merged-AndroidManifest.xml")!!
        val doc = DocumentBuilderFactory.newInstance().apply { isNamespaceAware = true }.newDocumentBuilder().parse(manifest)
        val ns = "http://schemas.android.com/apk/res/android"
        val activities = doc.getElementsByTagName("activity")
        val main = (0 until activities.length).map { activities.item(it) as Element }
            .single { it.getAttributeNS(ns, "name") == ".MainActivity" || it.getAttributeNS(ns, "name") == "com.viberpit.android.MainActivity" }
        assertEquals("true", main.getAttributeNS(ns, "exported"))
        val filters = main.getElementsByTagName("intent-filter")
        assertEquals(1, filters.length)
        val filter = filters.item(0) as Element
        fun names(tag: String) = filter.getElementsByTagName(tag).let { n -> (0 until n.length).map { n.item(it) as Element } }
        assertEquals(listOf("android.intent.action.VIEW"), names("action").map { it.getAttributeNS(ns, "name") })
        assertEquals(
            setOf("android.intent.category.DEFAULT", "android.intent.category.BROWSABLE"),
            names("category").map { it.getAttributeNS(ns, "name") }.toSet(),
        )
        val data = names("data").flatMap { d ->
            (0 until d.attributes.length).map { d.attributes.item(it).localName to d.attributes.item(it).nodeValue }
        }
        assertEquals(setOf("scheme" to "viberpit", "host" to "connect"), data.toSet())
    }
}
