package com.viberpit.android.voice

import android.content.Context
import android.content.Intent
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.os.Build
import android.os.Bundle
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.selects.select
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import kotlin.coroutines.CoroutineContext

/** Hears one utterance. */
interface Listener {
    /** The final transcript, or null for silence, an error, a timeout or [stop]. Never logged. */
    suspend fun listen(timeoutMs: Long = 8_000): String?

    /** Ends the current listen (it returns null). */
    fun stop()
}

/**
 * [SpeechRecognizer], on the main thread. Prefers the on-device recognizer (API 31+, when the
 * platform says it is available); when that fails for want of a language pack it falls back to
 * the default recognizer for the rest of this listener's life. Only final results count.
 *
 * Each listen holds `AUDIOFOCUS_GAIN_TRANSIENT_EXCLUSIVE` and, when a Bluetooth headset with a mic
 * is connected, routes input to it; both are undone on every exit path, cancellation included.
 * [timeoutMs] bounds the wait for speech to start; an utterance in progress gets up to
 * [MAX_UTTERANCE_MS] in all.
 */
class AndroidListener(
    context: Context,
    private val focus: AudioFocusEvents,
    private val main: CoroutineContext = Dispatchers.Main.immediate,
    private val route: (AudioManager) -> Route = ::routeBluetooth,
    private val recognizers: (Context, Boolean) -> SpeechRecognizer = ::createRecognizer,
) : Listener {
    private sealed interface Heard {
        class Text(val text: String) : Heard
        data object Nothing : Heard

        /** The on-device recognizer has no language pack: try the default one. */
        data object Unsupported : Heard
    }

    private val app = context.applicationContext
    private val audio: AudioManager = checkNotNull(app.getSystemService(AudioManager::class.java))

    @Volatile private var onDeviceFailed = false

    /** One listen; [stop] marks it so neither attempt (on-device nor fallback) outlives the stop. */
    private class Attempt {
        @Volatile var stopped = false

        @Volatile var result: CompletableDeferred<Heard>? = null
    }

    @Volatile private var current: Attempt? = null

    override suspend fun listen(timeoutMs: Long): String? = withContext(main) {
        val attempt = Attempt().also { current = it }
        val request = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_EXCLUSIVE)
            .setAudioAttributes(ATTRIBUTES)
            .setOnAudioFocusChangeListener(focus.listener)
            .build()
        if (audio.requestAudioFocus(request) != AudioManager.AUDIOFOCUS_REQUEST_GRANTED) return@withContext null
        var routed: Route? = null
        try {
            // Inside the try: routing can throw (a headset dropped since it was listed) and focus must still go back.
            routed = route(audio)
            var heard = recognize(onDevice = useOnDevice(), timeoutMs, attempt)
            if (heard == Heard.Unsupported) {
                onDeviceFailed = true
                heard = recognize(onDevice = false, timeoutMs, attempt)
            }
            (heard as? Heard.Text)?.text
        } finally {
            if (current === attempt) current = null
            try {
                routed?.restore()
            } finally {
                audio.abandonAudioFocusRequest(request)
            }
        }
    }

    override fun stop() {
        current?.let {
            it.stopped = true
            it.result?.complete(Heard.Nothing)
        }
    }

    private fun useOnDevice(): Boolean =
        !onDeviceFailed && Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && SpeechRecognizer.isOnDeviceRecognitionAvailable(app)

    private suspend fun recognize(onDevice: Boolean, timeoutMs: Long, attempt: Attempt): Heard {
        if (attempt.stopped) return Heard.Nothing
        val recognizer = try {
            recognizers(app, onDevice)
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            return if (onDevice) Heard.Unsupported else Heard.Nothing
        }
        val speaking = CompletableDeferred<Unit>()
        val result = CompletableDeferred<Heard>()
        attempt.result = result
        // Set-then-check pairs with stop()'s set-then-complete: a stop on either side is seen.
        if (attempt.stopped) result.complete(Heard.Nothing)
        try {
            recognizer.setRecognitionListener(
                object : RecognitionListener {
                    override fun onBeginningOfSpeech() {
                        speaking.complete(Unit)
                    }

                    override fun onResults(results: Bundle?) {
                        val text = results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                            ?.firstOrNull()?.takeIf { it.isNotBlank() }
                        result.complete(text?.let(Heard::Text) ?: Heard.Nothing)
                    }

                    override fun onError(error: Int) {
                        result.complete(if (onDevice && error in LANGUAGE_ERRORS) Heard.Unsupported else Heard.Nothing)
                    }

                    // Partial results are never acted on.
                    override fun onPartialResults(partialResults: Bundle?) = Unit
                    override fun onReadyForSpeech(params: Bundle?) = Unit
                    override fun onRmsChanged(rmsdB: Float) = Unit
                    override fun onBufferReceived(buffer: ByteArray?) = Unit
                    override fun onEndOfSpeech() = Unit
                    override fun onEvent(eventType: Int, params: Bundle?) = Unit
                },
            )
            recognizer.startListening(intent())
            return withTimeoutOrNull(MAX_UTTERANCE_MS) {
                val started = withTimeoutOrNull(timeoutMs) {
                    select {
                        speaking.onAwait { true }
                        result.onAwait { true }
                    }
                }
                if (started == null) null else result.await()
            } ?: Heard.Nothing
        } finally {
            attempt.result = null
            recognizer.cancel()
            recognizer.destroy()
        }
    }

    private fun intent(): Intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
        .putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
        .putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, false)
        .putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1)
        .putExtra(RecognizerIntent.EXTRA_CALLING_PACKAGE, app.packageName)

    /** An input routing applied for one listen. */
    fun interface Route {
        fun restore()
    }

    companion object {
        /** Input from a connected Bluetooth headset for this listen; [Route.restore] undoes it. */
        @Suppress("DEPRECATION") // startBluetoothSco / isBluetoothScoOn are the only way below API 31.
        fun routeBluetooth(audio: AudioManager): Route {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                val headset = audio.availableCommunicationDevices.firstOrNull {
                    it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO || it.type == AudioDeviceInfo.TYPE_BLE_HEADSET
                } ?: return Route {}
                if (!audio.setCommunicationDevice(headset)) return Route {}
                return Route { audio.clearCommunicationDevice() }
            }
            val connected = audio.getDevices(AudioManager.GET_DEVICES_INPUTS).any { it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO }
            if (!connected || !audio.isBluetoothScoAvailableOffCall) return Route {}
            audio.startBluetoothSco()
            audio.isBluetoothScoOn = true
            return Route {
                audio.isBluetoothScoOn = false
                audio.stopBluetoothSco()
            }
        }

        /** A listen that has started hearing speech ends by this cap regardless. */
        const val MAX_UTTERANCE_MS = 30_000L

        private val ATTRIBUTES: AudioAttributes = AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_ASSISTANT)
            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
            .build()

        /** ERROR_LANGUAGE_NOT_SUPPORTED (12), ERROR_LANGUAGE_UNAVAILABLE (13): no on-device pack. */
        private val LANGUAGE_ERRORS = setOf(12, 13)

        /** On-device when asked (API 31+), else the default recognizer — never `EXTRA_PREFER_OFFLINE`. */
        fun createRecognizer(context: Context, onDevice: Boolean): SpeechRecognizer =
            if (onDevice && Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                SpeechRecognizer.createOnDeviceSpeechRecognizer(context)
            } else {
                SpeechRecognizer.createSpeechRecognizer(context)
            }
    }
}
