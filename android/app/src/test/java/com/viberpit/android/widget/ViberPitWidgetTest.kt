package com.viberpit.android.widget

import android.app.Application
import android.content.Context
import android.view.View
import android.widget.FrameLayout
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import androidx.glance.ExperimentalGlanceApi
import androidx.glance.appwidget.compose
import androidx.glance.appwidget.testing.unit.runGlanceAppWidgetUnitTest
import androidx.glance.testing.unit.hasContentDescriptionEqualTo
import androidx.glance.testing.unit.hasText
import androidx.glance.testing.unit.hasTextEqualTo
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import com.viberpit.android.R
import com.viberpit.android.web.WebHostActivity
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.runBlocking
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf

@RunWith(RobolectricTestRunner::class)
class ViberPitWidgetTest {
    private val context: Context = ApplicationProvider.getApplicationContext()
    private val origin = "https://a.example.ts.net"
    private val host = "a.example.ts.net"
    private val now = 1_000_000_000L

    private fun counts(needsYou: Int, working: Int = 2, waiting: Int = 1, id: String? = null, ageMs: Long = 0, stale: Boolean = false) =
        WidgetState.Counts(origin, host, WidgetCounts(needsYou, working, waiting, id), now - ageMs, stale)

    private fun text(state: WidgetState) = WidgetCopy.text(context.resources, state, now)

    @Test fun nothingNeedsYouAtZero() {
        val t = text(counts(0))
        assertEquals(host, t.host)
        assertEquals("Nothing needs you", t.headline)
        assertEquals("2 working · 1 waiting", t.detail)
        assertNull(t.updated)
    }

    @Test fun needsYouIsPlural() {
        assertEquals("1 needs you", text(counts(1, id = "s1")).headline)
        assertEquals("3 need you", text(counts(3)).headline)
        assertEquals("0 working · 0 waiting", text(counts(3, working = 0, waiting = 0)).detail)
    }

    @Test fun freshCountsShowNoAge() {
        assertNull(text(counts(2, ageMs = 3 * HOUR)).updated)
    }

    @Test fun staleCountsShowTheirAge() {
        assertEquals("Updated just now", text(counts(2, ageMs = 59_000, stale = true)).updated)
        assertEquals("Updated 1 min ago", text(counts(2, ageMs = 60_000, stale = true)).updated)
        assertEquals("Updated 12 min ago", text(counts(2, ageMs = 12 * MINUTE + 30_000, stale = true)).updated)
        assertEquals("Updated 59 min ago", text(counts(2, ageMs = HOUR - 1, stale = true)).updated)
        assertEquals("Updated 1 h ago", text(counts(2, ageMs = HOUR, stale = true)).updated)
        assertEquals("Updated 23 h ago", text(counts(2, ageMs = 24 * HOUR - 1, stale = true)).updated)
        assertEquals("Updated 1 day ago", text(counts(2, ageMs = 24 * HOUR, stale = true)).updated)
        assertEquals("Updated 3 days ago", text(counts(2, ageMs = 3 * 24 * HOUR, stale = true)).updated)
        // A clock that moved backwards is not a negative age.
        assertEquals("Updated just now", text(counts(2, ageMs = -5 * MINUTE, stale = true)).updated)
    }

    @Test fun stateCopy() {
        text(WidgetState.SignIn(origin)).let {
            assertEquals(host, it.host)
            assertEquals("Open ViberPit to sign in", it.headline)
            assertNull(it.detail)
            assertNull(it.updated)
        }
        text(WidgetState.ServerTooOld(origin)).let {
            assertEquals(host, it.host)
            assertEquals("Update ViberPit on $host for the widget", it.headline)
        }
        text(WidgetState.NoCounts(origin)).let {
            assertEquals(host, it.host)
            assertEquals("No counts from $host yet", it.headline)
        }
        text(WidgetState.NoServer).let {
            assertNull(it.host)
            assertEquals("Choose a server", it.headline)
            assertNull(it.detail)
        }
    }

    @Test fun contentDescriptionReadsTheSameText() {
        assertEquals(
            "$host. 3 need you. 2 working · 1 waiting. Updated 12 min ago",
            text(counts(3, ageMs = 12 * MINUTE, stale = true)).contentDescription,
        )
        assertEquals("Choose a server", text(WidgetState.NoServer).contentDescription)
    }

    @Test fun theSessionIdIsNeverShown() {
        val t = text(counts(1, id = "secret-session-id"))
        assertFalse(t.contentDescription.contains("secret-session-id"))
    }

    @Test fun rendersTheCountsAndTheirDescription() = runGlanceAppWidgetUnitTest {
        setContext(context)
        val t = WidgetCopy.text(context.resources, counts(3, ageMs = 12 * MINUTE, stale = true), now)
        provideComposable { WidgetContent(t) }
        onNode(hasTextEqualTo(host)).assertExists()
        onNode(hasTextEqualTo("3 need you")).assertExists()
        onNode(hasTextEqualTo("2 working · 1 waiting")).assertExists()
        onNode(hasTextEqualTo("Updated 12 min ago")).assertExists()
        onNode(hasContentDescriptionEqualTo(t.contentDescription)).assertExists()
    }

    @Test fun rendersOnlyTheHeadlineWithoutAServer() = runGlanceAppWidgetUnitTest {
        setContext(context)
        provideComposable { WidgetContent(WidgetCopy.text(context.resources, WidgetState.NoServer, now)) }
        onNode(hasTextEqualTo("Choose a server")).assertExists()
        onNode(hasText("working")).assertDoesNotExist()
    }

    /** The real widget, rendered to RemoteViews and inflated: a tap anywhere starts the link alias. */
    @OptIn(ExperimentalGlanceApi::class)
    private fun tap(state: WidgetState): android.content.Intent {
        val views = runBlocking {
            ViberPitWidget { flowOf(state) }.compose(context, size = DpSize(200.dp, 120.dp))
        }
        val root = views.apply(context, FrameLayout(context))
        val frame = root.findViewById<View>(R.id.widget_tap)
        assertNotNull("tap container missing from the rendered widget", frame)
        assertTrue(frame.performClick())
        return shadowOf(context as Application).nextStartedActivity
    }

    @Test fun aTapOnTheRenderedWidgetOpensTheOneSession() {
        val started = tap(counts(1, id = "s1"))
        assertEquals(WebHostActivity.NOTIFICATION_LINK, started.component?.className)
        assertEquals(origin to "/session/s1", WebHostActivity.notificationLink(started))
    }

    @Test fun aTapWithoutAServerOpensTheLauncherEntry() {
        val started = tap(WidgetState.NoServer)
        assertEquals(WebHostActivity::class.java.name, started.component?.className)
    }

    private companion object {
        const val MINUTE = 60_000L
        const val HOUR = 60 * MINUTE
    }
}
