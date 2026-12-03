package com.viberpit.android.voice

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import kotlinx.coroutines.CancellableContinuation
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withTimeoutOrNull
import java.util.concurrent.atomic.AtomicInteger
import kotlin.coroutines.resume

/** Says one thing aloud. */
interface Speaker {
    /** True when [text] was spoken to the end; false when interrupted, refused focus or unavailable. */
    suspend fun speak(text: String): Boolean

    /** Interrupts the current utterance (its [speak] returns false). */
    fun stop()
}

/** Audio focus taken away from the voice loop (a call, another assistant, navigation…). */
interface FocusEvents {
    val lost: Flow<Unit>
}

/**
 * One per voice loop, shared by [AndroidSpeaker] and [AndroidListener]: their focus requests
 * report a loss here. A duckable loss is not one (the system ducks the speech by itself).
 */
class AudioFocusEvents : FocusEvents {
    private val flow = MutableSharedFlow<Unit>(extraBufferCapacity = 1, onBufferOverflow = BufferOverflow.DROP_OLDEST)

    override val lost: Flow<Unit> = flow.asSharedFlow()

    val listener = AudioManager.OnAudioFocusChangeListener { change ->
        if (change == AudioManager.AUDIOFOCUS_LOSS || change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT) flow.tryEmit(Unit)
    }
}

/**
 * [TextToSpeech] as an assistant voice. Each utterance holds
 * `AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK` and releases it when it ends, however it ends. The text
 * is never logged. Call [close] when the loop is done with it.
 */
class AndroidSpeaker(
    context: Context,
    private val focus: AudioFocusEvents,
    engine: (Context, TextToSpeech.OnInitListener) -> TextToSpeech = ::TextToSpeech,
) : Speaker, AutoCloseable {
    private class Pending(val id: String, val cont: CancellableContinuation<Boolean>)

    private val audio: AudioManager = checkNotNull(context.applicationContext.getSystemService(AudioManager::class.java))
    private val ready = CompletableDeferred<Boolean>()
    private val ids = AtomicInteger()
    private val lock = Any()
    private var pending: Pending? = null

    private val tts: TextToSpeech = engine(context.applicationContext) { status -> ready.complete(status == TextToSpeech.SUCCESS) }

    init {
        tts.setAudioAttributes(ATTRIBUTES)
        tts.setOnUtteranceProgressListener(
            object : UtteranceProgressListener() {
                override fun onStart(utteranceId: String?) = Unit

                override fun onDone(utteranceId: String?) = finish(utteranceId, true)

                @Suppress("OVERRIDE_DEPRECATION")
                override fun onError(utteranceId: String?) = finish(utteranceId, false)

                override fun onError(utteranceId: String?, errorCode: Int) = finish(utteranceId, false)

                override fun onStop(utteranceId: String?, interrupted: Boolean) = finish(utteranceId, false)
            },
        )
    }

    override suspend fun speak(text: String): Boolean {
        if (withTimeoutOrNull(INIT_TIMEOUT_MS) { ready.await() } != true) return false
        val request = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
            .setAudioAttributes(ATTRIBUTES)
            .setOnAudioFocusChangeListener(focus.listener)
            .build()
        if (audio.requestAudioFocus(request) != AudioManager.AUDIOFOCUS_REQUEST_GRANTED) return false
        try {
            return suspendCancellableCoroutine { cont ->
                val id = "vp-${ids.incrementAndGet()}"
                val previous = synchronized(lock) { pending.also { pending = Pending(id, cont) } }
                previous?.cont?.resume(false)
                cont.invokeOnCancellation { if (take(id) != null) tts.stop() }
                if (tts.speak(text, TextToSpeech.QUEUE_FLUSH, null, id) != TextToSpeech.SUCCESS) take(id)?.cont?.resume(false)
            }
        } finally {
            audio.abandonAudioFocusRequest(request)
        }
    }

    override fun stop() {
        val current = synchronized(lock) { pending.also { pending = null } }
        tts.stop()
        current?.cont?.resume(false)
    }

    override fun close() {
        stop()
        tts.shutdown()
    }

    private fun finish(id: String?, spoken: Boolean) {
        take(id)?.cont?.resume(spoken)
    }

    /** Removes and returns the pending utterance [id], so exactly one path ever resumes it. */
    private fun take(id: String?): Pending? = synchronized(lock) {
        pending?.takeIf { it.id == id }?.also { pending = null }
    }

    private companion object {
        const val INIT_TIMEOUT_MS = 5_000L
        val ATTRIBUTES: AudioAttributes = AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_ASSISTANT)
            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
            .build()
    }
}
