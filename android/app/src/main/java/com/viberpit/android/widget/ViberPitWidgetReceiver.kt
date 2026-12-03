package com.viberpit.android.widget

import android.appwidget.AppWidgetManager
import android.content.Context
import androidx.glance.appwidget.GlanceAppWidget
import androidx.glance.appwidget.GlanceAppWidgetReceiver
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch

/**
 * The widget provider. Exported, as the platform requires for `APPWIDGET_UPDATE` (its only
 * action); it reads no extras of its own. The first placed widget starts the refresh schedule and
 * asks for counts now; removing the last one stops both. Updates re-assert the schedule.
 */
class ViberPitWidgetReceiver : GlanceAppWidgetReceiver() {
    override val glanceAppWidget: GlanceAppWidget = ViberPitWidget()

    override fun onEnabled(context: Context) {
        super.onEnabled(context)
        WidgetWork.schedule(context)
        // refreshSoon never throws and waits only for WorkManager's enqueue.
        // Null when called outside a delivered broadcast (as ActionReceiver allows): never NPE on a worker thread.
        val pending: PendingResult? = goAsync()
        CoroutineScope(Dispatchers.Default).launch {
            try {
                WidgetWork.refreshSoon(context.applicationContext)
            } finally {
                pending?.finish()
            }
        }
    }

    /**
     * Any app can send this exported receiver an explicit APPWIDGET_DISABLED, so the schedule is
     * cancelled only when no widget is placed any more.
     */
    override fun onDisabled(context: Context) {
        super.onDisabled(context)
        if (!WidgetWork.placed(context)) WidgetWork.cancel(context)
    }

    /** Every update re-asserts the periodic refresh (KEEP: an existing one is left alone), so a lost schedule heals. */
    override fun onUpdate(context: Context, appWidgetManager: AppWidgetManager, appWidgetIds: IntArray) {
        WidgetWork.schedule(context)
        super.onUpdate(context, appWidgetManager, appWidgetIds)
    }
}
