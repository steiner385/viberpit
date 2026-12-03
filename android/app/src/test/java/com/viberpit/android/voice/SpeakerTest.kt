package com.viberpit.android.voice

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioManager
import android.speech.tts.TextToSpeech
import androidx.test.core.app.ApplicationProvider
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.async
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.shadows.ShadowTextToSpeech

@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
class SpeakerTest {
    private val context: Context = ApplicationProvider.getApplicationContext()
    private val audio = shadowOf(context.getSystemService(AudioManager::class.java))
    private val focus = AudioFocusEvents()
    private lateinit var speaker: AndroidSpeaker
    private lateinit var tts: TextToSpeech

    @Before fun setUp() {
        speaker = AndroidSpeaker(context, focus)
        tts = ShadowTextToSpeech.getLastTextToSpeechInstance()
        shadowOf(tts).onInitListener.onInit(TextToSpeech.SUCCESS)
    }

    @Test fun focusIsRequestedAndAbandonedAroundEachUtterance() = runTest {
        for (n in 1..2) {
            val done = async { speaker.speak("hello $n") }
            runCurrent()
            val request = audio.lastAudioFocusRequest
            assertEquals(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK, request.durationHint)
            assertEquals(AudioAttributes.USAGE_ASSISTANT, request.audioFocusRequest.audioAttributes.usage)
            assertEquals(AudioAttributes.CONTENT_TYPE_SPEECH, request.audioFocusRequest.audioAttributes.contentType)
            assertEquals("hello $n", shadowOf(tts).lastSpokenText)
            if (n == 1) assertNull(audio.lastAbandonedAudioFocusRequest)
            shadowOf(tts).utteranceProgressListener.onDone("vp-$n")
            assertTrue(done.await())
            assertSame(request.audioFocusRequest, audio.lastAbandonedAudioFocusRequest)
        }
    }

    @Test fun refusedFocusSpeaksNothing() = runTest {
        audio.setNextFocusRequestResponse(AudioManager.AUDIOFOCUS_REQUEST_FAILED)
        assertFalse(speaker.speak("hello"))
        assertNull(shadowOf(tts).lastSpokenText)
    }

    @Test fun stopInterruptsAndReleasesFocus() = runTest {
        val done = async { speaker.speak("hello") }
        runCurrent()
        val request = audio.lastAudioFocusRequest
        speaker.stop()
        assertFalse(done.await())
        assertTrue(shadowOf(tts).isStopped)
        assertSame(request.audioFocusRequest, audio.lastAbandonedAudioFocusRequest)
    }

    @Test fun cancellationStopsTheEngineAndReleasesFocus() = runTest {
        val job = launch { speaker.speak("hello") }
        runCurrent()
        val request = audio.lastAudioFocusRequest
        job.cancel()
        runCurrent()
        assertTrue(shadowOf(tts).isStopped)
        assertSame(request.audioFocusRequest, audio.lastAbandonedAudioFocusRequest)
    }

    @Test fun aFocusLossIsReported() = runTest {
        val lost = async { focus.lost.first() }
        runCurrent()
        val job = launch { speaker.speak("hello") }
        runCurrent()
        // The request's listener is a hidden getter; reach it as the platform would.
        val request = audio.lastAudioFocusRequest.audioFocusRequest
        val listener = request.javaClass.getMethod("getOnAudioFocusChangeListener").invoke(request)
            as AudioManager.OnAudioFocusChangeListener
        listener.onAudioFocusChange(AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK)
        runCurrent()
        assertFalse(lost.isCompleted)
        listener.onAudioFocusChange(AudioManager.AUDIOFOCUS_LOSS_TRANSIENT)
        runCurrent()
        assertTrue(lost.isCompleted)
        job.cancel()
    }
}
