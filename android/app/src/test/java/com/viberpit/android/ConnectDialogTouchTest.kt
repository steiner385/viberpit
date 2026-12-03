package com.viberpit.android

import android.content.Intent
import android.net.Uri
import android.view.View
import android.view.ViewGroup
import com.viberpit.android.auth.TestTokenStores
import com.viberpit.android.server.ServerProbe.ProbeResult
import com.viberpit.android.server.ServerStore
import org.junit.After
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.shadows.ShadowDialog
import java.io.File

/**
 * Tapjacking: an overlay must not be able to steer a tap onto "Add". The confirm dialog's window
 * drops touches while another window covers it. One test per class: Compose under Robolectric
 * composes the first activity of a class only.
 */
@RunWith(RobolectricTestRunner::class)
class ConnectDialogTouchTest {
    @get:Rule val tmp = TemporaryFolder()

    @After fun tearDown() {
        MainActivity.runtime = MainActivity.defaultRuntime
    }

    @Test fun theConfirmDialogFiltersObscuredTouches() {
        val store = ServerStore.create(
            File(tmp.root, "s.preferences_pb"),
            TestTokenStores.create(File(tmp.root, "t.preferences_pb")),
        )
        MainActivity.runtime = {
            object : PickerRuntime {
                override val servers = store
                override fun probe(origin: String) = ProbeResult.NotViberPit
            }
        }
        val link = Intent(Intent.ACTION_VIEW, Uri.parse("viberpit://connect?server=${Uri.encode("https://x.ts.net")}"))
        Robolectric.buildActivity(MainActivity::class.java, link).setup()
        val dialog = ShadowDialog.getLatestDialog()
        assertNotNull("the confirm dialog is showing", dialog)
        val views = generateSequence(listOf<View>(dialog.window!!.decorView)) { level ->
            level.flatMap { v -> (v as? ViewGroup)?.let { g -> (0 until g.childCount).map(g::getChildAt) }.orEmpty() }
                .ifEmpty { null }
        }.flatten().toList()
        assertTrue(
            "some view above the buttons filters obscured touches",
            views.any { it.filterTouchesWhenObscured },
        )
    }
}
