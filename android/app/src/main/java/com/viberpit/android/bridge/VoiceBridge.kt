package com.viberpit.android.bridge

import android.app.Activity
import com.viberpit.android.voice.VoiceControl
import com.viberpit.android.voice.VoiceMode
import com.viberpit.android.voice.VoiceSupport
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.util.concurrent.atomic.AtomicBoolean

/** What [NativeBridge]'s voice methods reach; arguments are already validated. */
interface VoiceBridge {
    /**
     * The server serves the device watch (`nativeApp.voiceWatch`): the `"voice"` capability. Never
     * waits: answers from what is known now (false until a check has said yes).
     */
    fun supported(): Boolean

    /** False when voice did not start (refused, or the permission screen opened instead). */
    fun start(): Boolean

    /** Voice off; a followed session stays followed. */
    fun stop()

    /** False when the follow could not start. */
    suspend fun follow(sessionId: String, title: String): Boolean

    fun unfollow()
}

/**
 * [VoiceSupport] for one server, checked in the background on [scope]: [supported] never waits
 * on the network (a blocking config read cannot be interrupted, and the web's bridge call times
 * out). One check at a time; a definite answer is kept, Unknown (offline, 5xx) is asked again.
 */
class SupportCache(private val scope: CoroutineScope, private val ask: suspend () -> VoiceSupport) {
    @Volatile private var known: VoiceSupport? = null
    private val asking = AtomicBoolean(false)

    /** Starts a check unless one is running or the answer is known. */
    fun warm() {
        if (known != null || !asking.compareAndSet(false, true)) return
        scope.launch {
            try {
                val answer = ask()
                if (answer != VoiceSupport.Unknown) known = answer
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                // Unknown: asked again next time.
            } finally {
                asking.set(false)
            }
        }
    }

    fun supported(): Boolean {
        warm()
        return known == VoiceSupport.Supported
    }
}

/**
 * The WebView host's voice side, on [origin] (its server). Runs from the visible activity, so a
 * foreground-service start is allowed. [scope] (the activity's) runs the support check.
 */
class ActivityVoiceBridge(private val activity: Activity, private val origin: String, scope: CoroutineScope) : VoiceBridge {
    private val support = SupportCache(scope) {
        withContext(Dispatchers.IO) { VoiceControl.runtime(activity.applicationContext).support(origin) }
    }

    /** Starts the support check early, so the page's first capabilities() can already say "voice". */
    fun warm() = support.warm()

    override fun supported(): Boolean = support.supported()

    override fun start(): Boolean = VoiceControl.start(activity, VoiceMode.Voice)

    override fun stop() = VoiceControl.stopVoice(activity)

    override suspend fun follow(sessionId: String, title: String): Boolean = VoiceControl.follow(activity, origin, sessionId, title)

    override fun unfollow() = VoiceControl.unfollow(activity)
}
