package com.viberpit.android.widget

import android.appwidget.AppWidgetManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.os.Looper
import android.util.Log
import androidx.test.core.app.ApplicationProvider
import androidx.work.Configuration
import androidx.work.WorkInfo
import androidx.work.WorkManager
import androidx.work.testing.SynchronousExecutor
import androidx.work.testing.WorkManagerTestInitHelper
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.shadow.api.Shadow
import org.robolectric.shadows.ShadowBroadcastPendingResult

/** The provider is exported (APPWIDGET_UPDATE), so any app can send it an explicit broadcast. */
@RunWith(RobolectricTestRunner::class)
class ViberPitWidgetReceiverTest {
    private val context: Context = ApplicationProvider.getApplicationContext()
    private val wm get() = WorkManager.getInstance(context)
    private var placed = true

    @Before fun setUp() {
        WorkManagerTestInitHelper.initializeTestWorkManager(
            context,
            Configuration.Builder().setExecutor(SynchronousExecutor()).setMinimumLoggingLevel(Log.DEBUG).build(),
        )
        WidgetWork.placed = { placed }
        WidgetWork.refresh = { WidgetState.NoServer }
        WidgetWork.redraw = {}
    }

    @After fun tearDown() = WidgetWork.resetForTests()

    private fun periodic() = wm.getWorkInfosForUniqueWork(WidgetWork.PERIODIC).get().filter { !it.state.isFinished }

    /**
     * Delivers [intent] the way the system would: Robolectric routes no broadcast to this receiver,
     * so it is called directly, but with a real PendingResult attached and awaited.
     *
     * Without one, `goAsync()` returns null and Glance's own `goAsync` coroutine (its onUpdate
     * runs the update on Dispatchers.Default) NPEs on `pendingResult.finish()` after the test has
     * returned. kotlinx-coroutines-test collects that stray exception and fails whichever `runTest`
     * starts next — ViberPitWidgetTest, about two runs in three.
     */
    private fun deliver(intent: Intent) {
        val pending = pendingResult()
        val receiver = ViberPitWidgetReceiver()
        // Both are @hide; the system calls them around onReceive.
        BroadcastReceiver::class.java.getMethod("setPendingResult", BroadcastReceiver.PendingResult::class.java)
            .invoke(receiver, pending)
        receiver.onReceive(context, intent)
        // The system finishes the result when onReceive returns, unless the receiver took it (goAsync).
        val kept = BroadcastReceiver::class.java.getMethod("getPendingResult").invoke(receiver) as BroadcastReceiver.PendingResult?
        kept?.finish()
        val done = Shadow.extract<ShadowBroadcastPendingResult>(pending).future
        val deadline = System.currentTimeMillis() + 5_000
        while (!done.isDone) {
            check(System.currentTimeMillis() < deadline) { "the broadcast never finished" }
            shadowOf(Looper.getMainLooper()).idle()
            Thread.sleep(5)
        }
        shadowOf(Looper.getMainLooper()).idle()
    }

    /** `ShadowBroadcastPendingResult.create` is package-private; it is the only way to build a PendingResult here. */
    private fun pendingResult(): BroadcastReceiver.PendingResult =
        ShadowBroadcastPendingResult::class.java
            .getDeclaredMethod("create", Int::class.java, String::class.java, Bundle::class.java, Boolean::class.java)
            .apply { isAccessible = true }
            .invoke(null, 0, null, null, false) as BroadcastReceiver.PendingResult

    /** APPWIDGET_DISABLED, as any app can send it to the exported receiver. */
    private fun disable() = deliver(Intent(AppWidgetManager.ACTION_APPWIDGET_DISABLED))

    /** APPWIDGET_UPDATE for one widget, as the platform (or any app) would send it. */
    private fun update() = deliver(
        // AppWidgetProvider calls onUpdate only with at least one id.
        Intent(AppWidgetManager.ACTION_APPWIDGET_UPDATE).putExtra(AppWidgetManager.EXTRA_APPWIDGET_IDS, intArrayOf(1)),
    )

    @Test fun aForgedDisableWhileAWidgetIsPlacedKeepsTheSchedule() {
        WidgetWork.schedule(context)
        assertEquals(1, periodic().size)
        disable()
        assertEquals(1, periodic().size)
    }

    @Test fun aRealDisableAfterTheLastWidgetCancelsTheSchedule() {
        WidgetWork.schedule(context)
        placed = false
        disable()
        assertEquals(emptyList<WorkInfo>(), periodic())
    }

    @Test fun anUpdateReschedulesALostSchedule() {
        WidgetWork.schedule(context)
        WidgetWork.cancel(context)
        assertEquals(emptyList<WorkInfo>(), periodic())
        update()
        assertEquals(1, periodic().size)
        // KEEP: a second update leaves the existing schedule alone.
        val id = periodic().single().id
        update()
        assertEquals(id, periodic().single().id)
    }
}
