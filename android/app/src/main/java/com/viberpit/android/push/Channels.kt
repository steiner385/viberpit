package com.viberpit.android.push

import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context

/**
 * One notification channel per kind of push, plus the voice service's own two. The ids are part of the user's settings (each
 * channel's sound, importance and on/off live under them), so they never change.
 */
enum class Channel(val id: String, val label: String, val importance: Int) {
    PERMISSION("permission", "Permission requests", NotificationManager.IMPORTANCE_HIGH),
    NEEDS_YOU("needs_you", "Needs you", NotificationManager.IMPORTANCE_HIGH),
    DECISION("decision", "Decisions", NotificationManager.IMPORTANCE_DEFAULT),
    DONE("done", "Finished sessions", NotificationManager.IMPORTANCE_LOW),
    CI("ci", "CI and PRs", NotificationManager.IMPORTANCE_DEFAULT),
    OTHER("other", "Other", NotificationManager.IMPORTANCE_LOW),

    /** The voice service's ongoing notification and why it stopped. Not a push kind. */
    VOICE("voice", "Voice loop", NotificationManager.IMPORTANCE_LOW),

    /** A followed session's progress. Not a push kind. */
    PROGRESS("progress", "Session progress", NotificationManager.IMPORTANCE_LOW),
}

object Channels {
    /** The channel for a payload `kind` (the server's event class); anything unknown is [Channel.OTHER]. */
    fun forKind(kind: String): Channel = when (kind) {
        PushPayload.PERMISSION_NEEDED -> Channel.PERMISSION
        PushPayload.NEEDS_INPUT -> Channel.NEEDS_YOU
        PushPayload.DECISION_NEEDED -> Channel.DECISION
        PushPayload.SESSION_ENDED -> Channel.DONE
        "pr_broke", "pr_merged", "ci_systemic_red", "ci_spend_alarm" -> Channel.CI
        else -> Channel.OTHER
    }

    /** Idempotent: creating an existing channel only updates its name, never the user's choices. */
    fun ensure(context: Context) {
        val manager = context.getSystemService(NotificationManager::class.java) ?: return
        manager.createNotificationChannels(Channel.entries.map { NotificationChannel(it.id, it.label, it.importance) })
    }
}
