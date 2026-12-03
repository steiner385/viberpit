package com.viberpit.android.widget

import com.viberpit.android.push.PushPayload
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import org.json.JSONException
import org.json.JSONObject

/**
 * The server's needs-you summary (`GET /api/sessions/attention`): the web Sessions badge's own
 * counts, computed on the server by the one triage rule (`server/sessions/triage.py`). The phone
 * never computes these; it only shows them.
 */
data class WidgetCounts(
    val needsYou: Int,
    val working: Int,
    val waiting: Int,
    val onlyNeedsYouSessionId: String?,
) {
    companion object {
        /**
         * Tolerant: a missing, negative or non-integer count gives null (the whole reply is unusable).
         * [onlyNeedsYouSessionId] is kept only when it passes [PushPayload.isSafeId] and exactly one
         * session needs you; otherwise it is null and the counts stand.
         */
        fun parse(json: String): WidgetCounts? {
            val o = try {
                JSONObject(json)
            } catch (_: JSONException) {
                return null
            }
            val needsYou = o.count("needsYou") ?: return null
            val working = o.count("working") ?: return null
            val waiting = o.count("waiting") ?: return null
            val id = (o.opt("onlyNeedsYouSessionId") as? String)?.takeIf { needsYou == 1 && PushPayload.isSafeId(it) }
            return WidgetCounts(needsYou, working, waiting, id)
        }

        private fun JSONObject.count(key: String): Int? = when (val v = opt(key)) {
            is Int -> v
            is Long -> v.takeIf { it <= Int.MAX_VALUE }?.toInt()
            else -> null
        }?.takeIf { it >= 0 }
    }
}

/** What the widget shows. Only counts and the server's host, never session titles or text (lock screen). */
sealed interface WidgetState {
    /** No active server is saved. */
    data object NoServer : WidgetState

    /** No device token for [origin] (never signed in, or revoked): "Sign in". */
    data class SignIn(val origin: String) : WidgetState

    /** [origin] predates the summary (`nativeApp.attention` absent, or the route 403/404s): "Update server". */
    data class ServerTooOld(val origin: String) : WidgetState

    /** Nothing to show for [origin] yet: never fetched, or every fetch so far failed. Never another origin's counts. */
    data class NoCounts(val origin: String) : WidgetState

    /** The server's counts as of [fetchedAtMs]; [stale] when the latest refresh failed and these are the last good ones. */
    data class Counts(
        val origin: String,
        val host: String,
        val counts: WidgetCounts,
        val fetchedAtMs: Long,
        val stale: Boolean,
    ) : WidgetState

    companion object {
        /** The origin a state belongs to (null for [NoServer]). */
        fun originOf(state: WidgetState): String? = when (state) {
            NoServer -> null
            is SignIn -> state.origin
            is ServerTooOld -> state.origin
            is NoCounts -> state.origin
            is Counts -> state.origin
        }

        /** The server's host, as the widget labels it. */
        fun host(origin: String): String = origin.toHttpUrlOrNull()?.host ?: origin

        /**
         * The one failure rule: [next] replaces [previous], except that a failed refresh ([NoCounts])
         * keeps what the same origin last showed: its [Counts], marked stale with their original
         * age, or its [SignIn] / [ServerTooOld] (a blip does not hide "Sign in" or "Update server").
         */
        fun settle(previous: WidgetState, next: WidgetState): WidgetState = when {
            next !is NoCounts || originOf(previous) != next.origin -> next
            previous is Counts -> previous.copy(stale = true)
            else -> previous
        }
    }
}
