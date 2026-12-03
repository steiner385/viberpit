package com.viberpit.android.widget

import android.content.Context
import android.content.Intent
import androidx.test.core.app.ApplicationProvider
import com.viberpit.android.web.WebHostActivity
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf

@RunWith(RobolectricTestRunner::class)
class WidgetLinkTest {
    private val context: Context = ApplicationProvider.getApplicationContext()
    private val origin = "https://a.example.ts.net"

    private fun counts(needsYou: Int, id: String? = null) =
        WidgetState.Counts(origin, "a.example.ts.net", WidgetCounts(needsYou, 2, 1, id), 5L, stale = false)

    @Test fun oneSessionNeedingYouOpensThatSession() {
        assertEquals("/session/s1", WidgetLink.path(counts(1, "s1")))
    }

    @Test fun otherCountsOpenTheSessionsList() {
        assertEquals("/sessions", WidgetLink.path(counts(0)))
        assertEquals("/sessions", WidgetLink.path(counts(3)))
        // A stale count still opens the list (the app then shows what is current).
        assertEquals("/sessions", WidgetLink.path(counts(3).copy(stale = true)))
    }

    @Test fun everyOtherStateOpensTheAppAtItsStartPage() {
        assertNull(WidgetLink.path(WidgetState.SignIn(origin)))
        assertNull(WidgetLink.path(WidgetState.ServerTooOld(origin)))
        assertNull(WidgetLink.path(WidgetState.NoCounts(origin)))
        assertNull(WidgetLink.path(WidgetState.NoServer))
    }

    @Test fun aServerStateTapTargetsTheNonExportedLinkAliasImmutably() {
        for ((state, path) in listOf(
            counts(1, "s1") to "/session/s1",
            counts(4) to "/sessions",
            WidgetState.SignIn(origin) to null,
            WidgetState.ServerTooOld(origin) to null,
            WidgetState.NoCounts(origin) to null,
        )) {
            val pi = WidgetLink.pendingIntent(context, state)
            assertTrue("$state", pi.isImmutable)
            val intent = shadowOf(pi).savedIntent
            assertEquals("$state", WebHostActivity.NOTIFICATION_LINK, intent.component?.className)
            assertEquals("$state", origin, intent.getStringExtra(WebHostActivity.EXTRA_ORIGIN))
            assertEquals("$state", path, intent.getStringExtra(WebHostActivity.EXTRA_PATH))
            // The host honors it as a link (the same reader notification taps go through).
            assertEquals("$state", origin to path, WebHostActivity.notificationLink(intent))
        }
    }

    @Test fun noServerOpensTheLauncherEntryWhichShowsThePicker() {
        val pi = WidgetLink.pendingIntent(context, WidgetState.NoServer)
        assertTrue(pi.isImmutable)
        val intent = shadowOf(pi).savedIntent
        assertEquals(WebHostActivity::class.java.name, intent.component?.className)
        assertNull(WebHostActivity.notificationLink(intent))
        assertTrue(intent.flags and Intent.FLAG_ACTIVITY_NEW_TASK != 0)
    }

    @Test fun eachTargetHasItsOwnRequestCode() {
        val codes = listOf(
            WidgetState.NoServer,
            WidgetState.SignIn(origin),
            counts(3),
            counts(1, "s1"),
        ).map { shadowOf(WidgetLink.pendingIntent(context, it)).requestCode }
        assertEquals(codes.toString(), codes.size, codes.toSet().size)
        // States that open the same page share one code: SignIn, ServerTooOld and NoCounts.
        assertEquals(
            setOf(shadowOf(WidgetLink.pendingIntent(context, WidgetState.SignIn(origin))).requestCode),
            setOf(WidgetState.ServerTooOld(origin), WidgetState.NoCounts(origin))
                .map { shadowOf(WidgetLink.pendingIntent(context, it)).requestCode }.toSet(),
        )
    }

    @Test fun aLaterTapForAnotherSessionCarriesThatSession() {
        WidgetLink.pendingIntent(context, counts(1, "s1"))
        val pi = WidgetLink.pendingIntent(context, counts(1, "s2"))
        assertEquals("/session/s2", shadowOf(pi).savedIntent.getStringExtra(WebHostActivity.EXTRA_PATH))
    }
}
