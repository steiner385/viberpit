package com.viberpit.android.widget

import android.appwidget.AppWidgetManager
import android.content.Context
import android.content.Intent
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

    /** APPWIDGET_DISABLED, as any app can send it to the exported receiver. Delivered directly: Robolectric routes no broadcast to it. */
    private fun disable() {
        ViberPitWidgetReceiver().onReceive(context, Intent(AppWidgetManager.ACTION_APPWIDGET_DISABLED))
        shadowOf(Looper.getMainLooper()).idle()
    }

    /** APPWIDGET_UPDATE for one widget, as the platform (or any app) would send it. */
    private fun update() {
        ViberPitWidgetReceiver().onReceive(
            context,
            // AppWidgetProvider calls onUpdate only with at least one id.
            Intent(AppWidgetManager.ACTION_APPWIDGET_UPDATE).putExtra(AppWidgetManager.EXTRA_APPWIDGET_IDS, intArrayOf(1)),
        )
        shadowOf(Looper.getMainLooper()).idle()
    }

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
