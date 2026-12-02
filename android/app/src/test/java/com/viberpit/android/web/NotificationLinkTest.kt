package com.viberpit.android.web

import android.content.Context
import android.content.Intent
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

@RunWith(RobolectricTestRunner::class)
class NotificationLinkTest {
    private val context: Context = ApplicationProvider.getApplicationContext()
    private val origin = "https://edge.tail1234.ts.net"

    @Test fun aliasIntentCarriesTheLink() {
        val intent = WebHostActivity.notificationIntent(context, origin, "/sessions/s1")
        assertEquals(origin to "/sessions/s1", WebHostActivity.notificationLink(intent))
    }

    @Test fun relaunchFromRecentsIgnoresTheStaleLink() {
        val intent = WebHostActivity.notificationIntent(context, origin, "/sessions/s1")
            .addFlags(Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY)
        assertNull(WebHostActivity.notificationLink(intent))
    }

    @Test fun theExportedEntryNeverCarriesALink() {
        val intent = Intent(context, WebHostActivity::class.java)
            .putExtra(WebHostActivity.EXTRA_ORIGIN, origin)
            .putExtra(WebHostActivity.EXTRA_PATH, "/sessions/s1")
        assertNull(WebHostActivity.notificationLink(intent))
        assertNull(WebHostActivity.notificationLink(null))
    }
}
