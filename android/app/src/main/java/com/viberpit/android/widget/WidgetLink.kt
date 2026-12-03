package com.viberpit.android.widget

import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import com.viberpit.android.web.WebHostActivity

/** Where a widget tap goes. Only a path and the active server's origin; never anything the tap could be steered by. */
object WidgetLink {
    const val SESSIONS_PATH = "/sessions"

    // One request code per target, so no two targets ever share (and rewrite) one PendingIntent.
    internal const val REQUEST_CHOOSE_SERVER = 7_001
    internal const val REQUEST_START_PAGE = 7_002
    internal const val REQUEST_SESSIONS = 7_003
    internal const val REQUEST_SESSION = 7_004

    /**
     * The page a tap opens on the state's server: the one session that needs you, else the
     * sessions list; null (the app's start page) when there are no counts to act on.
     */
    fun path(state: WidgetState): String? = when (state) {
        is WidgetState.Counts -> state.counts.onlyNeedsYouSessionId?.let { "/session/$it" } ?: SESSIONS_PATH
        is WidgetState.SignIn, is WidgetState.ServerTooOld, is WidgetState.NoCounts, WidgetState.NoServer -> null
    }

    /**
     * Immutable, so nothing can be merged into it ([Intent.fillIn] is never relied on). A state with
     * a server opens it through the non-exported notification link alias; [WidgetState.NoServer]
     * opens the launcher entry, which shows the server picker.
     */
    fun pendingIntent(context: Context, state: WidgetState): PendingIntent {
        val origin = WidgetState.originOf(state)
        val path = path(state)
        val (code, intent) = if (origin == null) {
            REQUEST_CHOOSE_SERVER to Intent(context, WebHostActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
        } else {
            val code = when (path) {
                null -> REQUEST_START_PAGE
                SESSIONS_PATH -> REQUEST_SESSIONS
                else -> REQUEST_SESSION
            }
            code to WebHostActivity.notificationIntent(context, origin, path)
        }
        return PendingIntent.getActivity(context, code, intent, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
    }
}
