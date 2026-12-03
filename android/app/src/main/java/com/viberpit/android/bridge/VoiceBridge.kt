package com.viberpit.android.bridge

import android.app.Activity
import com.viberpit.android.voice.VoiceControl
import com.viberpit.android.voice.VoiceMode
import com.viberpit.android.voice.VoiceSupport

/** What [NativeBridge]'s voice methods reach; arguments are already validated. */
interface VoiceBridge {
    /** The server serves the device watch (`nativeApp.voiceWatch`): the `"voice"` capability. */
    suspend fun supported(): Boolean

    /** False when voice did not start (refused, or the permission screen opened instead). */
    fun start(): Boolean

    /** Voice off; a followed session stays followed. */
    fun stop()

    /** False when the follow could not start. */
    fun follow(sessionId: String, title: String): Boolean

    fun unfollow()
}

/**
 * The WebView host's voice side, on [origin] (its server). Runs from the visible activity, so a
 * foreground-service start is allowed.
 */
class ActivityVoiceBridge(private val activity: Activity, private val origin: String) : VoiceBridge {
    /** A definite answer is kept for this page host; Unknown (offline, 5xx) is asked again. */
    @Volatile private var support: VoiceSupport? = null

    override suspend fun supported(): Boolean {
        val known = support ?: VoiceControl.runtime(activity.applicationContext).support(origin)
            .also { if (it != VoiceSupport.Unknown) support = it }
        return known == VoiceSupport.Supported
    }

    override fun start(): Boolean = VoiceControl.start(activity, VoiceMode.Voice)

    override fun stop() = VoiceControl.stopVoice(activity)

    override fun follow(sessionId: String, title: String): Boolean = VoiceControl.follow(activity, origin, sessionId, title)

    override fun unfollow() = VoiceControl.unfollow(activity)
}
