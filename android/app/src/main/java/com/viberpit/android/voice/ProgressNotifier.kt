package com.viberpit.android.voice

import android.app.NotificationManager
import android.content.Context
import androidx.core.app.NotificationCompat
import com.viberpit.android.R
import com.viberpit.android.push.Channel
import com.viberpit.android.push.Channels
import com.viberpit.android.push.NotificationRenderer
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.launch

/**
 * The session this phone follows (one at a time; [VoiceControl.followed] holds it). [title] is
 * plain text, already capped by the bridge; [startedAt] is when the follow began.
 */
data class Followed(val origin: String, val sessionId: String, val title: String, val startedAt: Long)

/**
 * The live progress line for the followed session: one notification on [Channel.PROGRESS], keyed
 * by [tag]. Working shows a chronometer, NeedsYou removes the line (the needs-you push or the voice
 * loop takes over), Finished stays briefly and ends the follow. A tap opens the session.
 *
 * Not thread-safe: the service drives it from the main thread. Nothing it shows is logged.
 */
class ProgressNotifier(context: Context, private val clock: () -> Long = System::currentTimeMillis) {
    private val context = context.applicationContext
    private val manager = this.context.getSystemService(NotificationManager::class.java)

    /** Each session's latest phase, from the snapshot and the status frames since. */
    private val phases = HashMap<String, Phase>()

    /** The follow whose line is up (or deliberately removed, on NeedsYou), and its last phase. */
    private var shown: Followed? = null
    private var shownPhase: Phase? = null
    private var workingSince = 0L

    init {
        Channels.ensure(this.context)
    }

    /**
     * Applies one watch frame for [followed] (null: nothing is followed on this server). Returns
     * true when the followed session finished, which ends the follow.
     */
    fun update(followed: Followed?, frame: WatchFrame): Boolean {
        when (frame) {
            is WatchFrame.Snapshot -> {
                phases.clear()
                frame.sessions.forEach { phases[it.sessionId] = it.phase }
            }
            is WatchFrame.Status -> phases[frame.session.sessionId] = frame.session.phase
            else -> Unit
        }
        if (followed == null) {
            clear()
            return false
        }
        if (shown != followed) clear()
        return when (frame) {
            is WatchFrame.Reconnecting -> {
                post(followed, RECONNECTING, ongoing = true)
                shown = followed
                false
            }
            is WatchFrame.Snapshot -> phases[followed.sessionId]?.let { render(followed, it, clock()) } ?: false
            is WatchFrame.Status ->
                if (frame.session.sessionId == followed.sessionId) render(followed, frame.session.phase, clock()) else false
            else -> false
        }
    }

    /**
     * The follow changed without a frame (a new follow, or an unfollow): drops the old line and
     * shows the new session from what the watch already said, if it said anything. True, as for
     * [update], when that session has already finished, which ends the follow.
     */
    fun follow(followed: Followed?): Boolean {
        if (followed == shown) return false
        clear()
        if (followed == null) return false
        return phases[followed.sessionId]?.let { render(followed, it, followed.startedAt) } ?: false
    }

    private fun render(followed: Followed, phase: Phase, at: Long): Boolean {
        if (phase == Phase.Working && shownPhase != Phase.Working) workingSince = at
        shown = followed
        shownPhase = phase
        when (phase) {
            Phase.Working -> post(followed, WORKING, ongoing = true, chronometerFrom = workingSince)
            Phase.NeedsYou -> cancel(manager, followed)
            Phase.Other -> post(followed, IDLE, ongoing = true)
            Phase.Finished -> {
                post(followed, FINISHED, ongoing = false)
                // The Finished line outlives the follow; it times out on its own.
                shown = null
                shownPhase = null
                return true
            }
        }
        return false
    }

    private fun clear() {
        shown?.let { cancel(manager, it) }
        shown = null
        shownPhase = null
    }

    private fun post(followed: Followed, state: String, ongoing: Boolean, chronometerFrom: Long? = null) {
        val tag = tag(followed.sessionId)
        val builder = NotificationCompat.Builder(context, Channel.PROGRESS.id)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(text(followed, state))
            .setCategory(NotificationCompat.CATEGORY_PROGRESS)
            .setOngoing(ongoing)
            .setSilent(true)
            .setOnlyAlertOnce(true)
            .setContentIntent(NotificationRenderer.openIntent(context, followed.origin, "/session/${followed.sessionId}", tag))
        if (chronometerFrom != null) {
            builder.setWhen(chronometerFrom).setShowWhen(true).setUsesChronometer(true)
        } else {
            builder.setShowWhen(false)
        }
        if (!ongoing) builder.setAutoCancel(true).setTimeoutAfter(FINISHED_TIMEOUT_MS)
        manager.notify(tag, NotificationRenderer.idFor(tag), builder.build())
    }

    companion object {
        const val WORKING = "Working"
        const val FINISHED = "Finished"
        const val IDLE = "Idle"
        const val RECONNECTING = "Reconnecting…"
        private const val FINISHED_TIMEOUT_MS = 10_000L

        fun tag(sessionId: String) = "progress:$sessionId"

        /** "<title> · <state>"; the title is plain text (setContentTitle never parses markup). */
        fun text(followed: Followed, state: String) = "${followed.title.ifBlank { "Session" }} · $state"

        /** Removes [followed]'s progress line (an unfollow, or the service going away). */
        fun cancel(context: Context, followed: Followed) {
            context.getSystemService(NotificationManager::class.java)?.let { cancel(it, followed) }
        }

        private fun cancel(manager: NotificationManager, followed: Followed) {
            val tag = tag(followed.sessionId)
            manager.cancel(tag, NotificationRenderer.idFor(tag))
        }

        /**
         * The service's consumer of a run's watch on [origin]: tracks [VoiceControl.followed]
         * (a follow on another server is not this watch's) and ends the follow when its session
         * finishes. Returns when [frames] ends.
         */
        suspend fun watch(
            context: Context,
            origin: String,
            frames: Flow<WatchFrame>,
            clock: () -> Long = System::currentTimeMillis,
        ) = coroutineScope {
            val notifier = ProgressNotifier(context, clock)
            fun mine(f: Followed?) = f?.takeIf { it.origin == origin }
            // A follow of a session already finished (its usual resting state) ends at once, too.
            val follows = launch {
                VoiceControl.followed.collect { f ->
                    val followed = mine(f)
                    if (notifier.follow(followed) && followed != null) VoiceControl.followEnded(context, followed)
                }
            }
            try {
                frames.collect { frame ->
                    val followed = mine(VoiceControl.followed.value)
                    if (notifier.update(followed, frame) && followed != null) VoiceControl.followEnded(context, followed)
                }
            } finally {
                follows.cancel()
            }
        }
    }
}
