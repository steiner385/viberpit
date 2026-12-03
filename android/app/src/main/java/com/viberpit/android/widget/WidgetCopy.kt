package com.viberpit.android.widget

import android.content.res.Resources
import com.viberpit.android.R

/**
 * The widget's text for one state. Counts and the server's host only, never a session's title,
 * text or id: the widget can be on the lock screen.
 */
data class WidgetText(
    /** The server's host; null with no server. */
    val host: String?,
    /** The prominent line. */
    val headline: String,
    /** "N working · N waiting", with counts only. */
    val detail: String?,
    /** The counts' age, only when they are stale. */
    val updated: String?,
    /** Something needs you (the headline is emphasized). */
    val alert: Boolean = false,
) {
    /** What a screen reader says: the same text, in the same order. */
    val contentDescription: String get() = listOfNotNull(host, headline, detail, updated).joinToString(". ")
}

object WidgetCopy {
    private const val MINUTE_MS = 60_000L
    private const val HOUR_MS = 60 * MINUTE_MS
    private const val DAY_MS = 24 * HOUR_MS

    fun text(res: Resources, state: WidgetState, nowMs: Long): WidgetText = when (state) {
        WidgetState.NoServer -> WidgetText(null, res.getString(R.string.widget_choose_server), null, null)
        is WidgetState.SignIn -> WidgetState.host(state.origin).let {
            WidgetText(it, res.getString(R.string.widget_sign_in), null, null)
        }
        is WidgetState.ServerTooOld -> WidgetState.host(state.origin).let {
            WidgetText(it, res.getString(R.string.widget_update_server, it), null, null)
        }
        is WidgetState.NoCounts -> WidgetState.host(state.origin).let {
            WidgetText(it, res.getString(R.string.widget_no_counts, it), null, null)
        }
        is WidgetState.Counts -> {
            val c = state.counts
            WidgetText(
                host = state.host,
                headline = if (c.needsYou == 0) {
                    res.getString(R.string.widget_nothing_needs_you)
                } else {
                    res.getQuantityString(R.plurals.widget_needs_you, c.needsYou, c.needsYou)
                },
                detail = res.getString(R.string.widget_working_waiting, c.working, c.waiting),
                updated = if (state.stale) updated(res, nowMs - state.fetchedAtMs) else null,
                alert = c.needsYou > 0,
            )
        }
    }

    /** "Updated just now" under a minute (or a clock that moved back), then minutes, hours, days. */
    private fun updated(res: Resources, ageMs: Long): String = when {
        ageMs < MINUTE_MS -> res.getString(R.string.widget_updated_just_now)
        ageMs < HOUR_MS -> res.getString(R.string.widget_updated_minutes, (ageMs / MINUTE_MS).toInt())
        ageMs < DAY_MS -> res.getString(R.string.widget_updated_hours, (ageMs / HOUR_MS).toInt())
        else -> (ageMs / DAY_MS).coerceAtMost(Int.MAX_VALUE.toLong()).toInt().let {
            res.getQuantityString(R.plurals.widget_updated_days, it, it)
        }
    }
}
