package com.viberpit.android.widget

import android.content.Context
import androidx.glance.appwidget.GlanceAppWidget
import androidx.glance.appwidget.GlanceAppWidgetReceiver
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch

/**
 * The widget provider. Exported, as the platform requires for `APPWIDGET_UPDATE` (its only
 * action); it reads no extras of its own. The first placed widget starts the refresh schedule and
 * asks for counts now; removing the last one stops both.
 */
class ViberPitWidgetReceiver : GlanceAppWidgetReceiver() {
    override val glanceAppWidget: GlanceAppWidget = ViberPitWidget()

    override fun onEnabled(context: Context) {
        super.onEnabled(context)
        WidgetWork.schedule(context)
        // refreshSoon never throws and waits only for WorkManager's enqueue.
        val pending = goAsync()
        CoroutineScope(Dispatchers.Default).launch {
            try {
                WidgetWork.refreshSoon(context.applicationContext)
            } finally {
                pending.finish()
            }
        }
    }

    override fun onDisabled(context: Context) {
        super.onDisabled(context)
        WidgetWork.cancel(context)
    }
}
