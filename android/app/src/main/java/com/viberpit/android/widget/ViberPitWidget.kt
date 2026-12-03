package com.viberpit.android.widget

import android.content.Context
import android.widget.RemoteViews
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.glance.GlanceId
import androidx.glance.GlanceModifier
import androidx.glance.GlanceTheme
import androidx.glance.LocalSize
import androidx.glance.appwidget.AndroidRemoteViews
import androidx.glance.appwidget.GlanceAppWidget
import androidx.glance.appwidget.SizeMode
import androidx.glance.appwidget.appWidgetBackground
import androidx.glance.appwidget.cornerRadius
import androidx.glance.appwidget.provideContent
import androidx.glance.background
import androidx.glance.layout.Alignment
import androidx.glance.layout.Column
import androidx.glance.layout.fillMaxSize
import androidx.glance.layout.padding
import androidx.glance.semantics.contentDescription
import androidx.glance.semantics.semantics
import androidx.glance.text.FontWeight
import androidx.glance.text.Text
import androidx.glance.text.TextStyle
import com.viberpit.android.R
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.first

/**
 * The home-screen widget: the active server's needs-you, working and waiting counts, from
 * [WidgetStore.state] (refreshed by [WidgetWork]). Shows counts and the host only.
 */
class ViberPitWidget(
    private val states: (Context) -> Flow<WidgetState> = { WidgetStore.get(it).state },
) : GlanceAppWidget() {
    override val sizeMode: SizeMode = SizeMode.Exact

    override suspend fun provideGlance(context: Context, id: GlanceId) {
        val flow = states(context)
        val initial = flow.first()
        provideContent {
            val state by flow.collectAsState(initial)
            val text = WidgetCopy.text(context.resources, state, System.currentTimeMillis())
            GlanceTheme {
                TapFrame(context, state) { WidgetContent(text) }
            }
        }
    }
}

/**
 * The whole widget is one tap target: our own immutable [WidgetLink.pendingIntent] on a plain
 * container, because Glance's own start-activity actions pick their PendingIntent keys themselves.
 */
@Composable
private fun TapFrame(context: Context, state: WidgetState, content: @Composable () -> Unit) {
    val views = remember(state) {
        RemoteViews(context.packageName, R.layout.widget_tap).apply {
            setOnClickPendingIntent(R.id.widget_tap, WidgetLink.pendingIntent(context, state))
        }
    }
    AndroidRemoteViews(views, R.id.widget_tap, GlanceModifier.fillMaxSize(), content)
}

/**
 * Host, headline, detail and age, top to bottom. A short widget drops lines in this order: host,
 * then detail, then age (a stale count is never shown without its age while there is room for it).
 */
@Composable
internal fun WidgetContent(text: WidgetText) {
    val height = LocalSize.current.height
    val lines = when {
        height < 70.dp -> 2
        height < 100.dp -> 3
        else -> 4
    }
    // Lines after the headline, by priority.
    val shown = listOfNotNull(text.updated, text.detail, text.host).take(lines - 1).toSet()
    val colors = GlanceTheme.colors
    val secondary = TextStyle(color = colors.onSurfaceVariant, fontSize = 12.sp)
    Column(
        modifier = GlanceModifier
            .fillMaxSize()
            .appWidgetBackground()
            .background(colors.widgetBackground)
            .cornerRadius(16.dp)
            .padding(horizontal = 12.dp, vertical = 6.dp)
            .semantics { contentDescription = text.contentDescription },
        verticalAlignment = Alignment.CenterVertically,
    ) {
        text.host?.takeIf { it in shown }?.let { Text(it, style = secondary, maxLines = 1) }
        Text(
            text.headline,
            style = TextStyle(
                color = if (text.alert) colors.primary else colors.onSurface,
                fontSize = 17.sp,
                fontWeight = FontWeight.Bold,
            ),
            maxLines = 2,
        )
        text.detail?.takeIf { it in shown }?.let { Text(it, style = secondary, maxLines = 1) }
        text.updated?.takeIf { it in shown }?.let { Text(it, style = secondary, maxLines = 1) }
    }
}
