package com.viberpit.android.voice

import android.content.Context
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.Bundle
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import androidx.test.core.app.ApplicationProvider
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.async
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.shadows.AudioDeviceInfoBuilder
import org.robolectric.shadows.ShadowSpeechRecognizer
import kotlin.coroutines.EmptyCoroutineContext

@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
class ListenerTest {
    private val context: Context = ApplicationProvider.getApplicationContext()
    private val audioManager = context.getSystemService(AudioManager::class.java)
    private val audio = shadowOf(audioManager)
    private val created = mutableListOf<Boolean>()

    private fun listener() = AndroidListener(context, AudioFocusEvents(), main = EmptyCoroutineContext) { c, onDevice ->
        created += onDevice
        AndroidListener.createRecognizer(c, onDevice)
    }

    private fun latest() = shadowOf(ShadowSpeechRecognizer.getLatestSpeechRecognizer())

    private fun results(text: String) = Bundle().apply {
        putStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION, arrayListOf(text))
    }

    @After fun tearDown() = ShadowSpeechRecognizer.reset()

    @Test fun theOnDeviceRecognizerIsChosenWhenAvailable() = runTest {
        ShadowSpeechRecognizer.setIsOnDeviceRecognitionAvailable(true)
        val heard = async { listener().listen() }
        runCurrent()
        assertEquals(listOf(true), created)
        assertFalse(latest().lastRecognizerIntent.hasExtra(RecognizerIntent.EXTRA_PREFER_OFFLINE))
        latest().triggerOnResults(results("approve"))
        assertEquals("approve", heard.await())
    }

    @Test fun theDefaultRecognizerWhenOnDeviceIsUnavailable() = runTest {
        ShadowSpeechRecognizer.setIsOnDeviceRecognitionAvailable(false)
        val heard = async { listener().listen() }
        runCurrent()
        assertEquals(listOf(false), created)
        assertFalse(latest().lastRecognizerIntent.hasExtra(RecognizerIntent.EXTRA_PREFER_OFFLINE))
        latest().triggerOnResults(results("deny"))
        assertEquals("deny", heard.await())
    }

    @Test fun aMissingLanguagePackFallsBackAndRemembers() = runTest {
        ShadowSpeechRecognizer.setIsOnDeviceRecognitionAvailable(true)
        val l = listener()
        val first = async { l.listen() }
        runCurrent()
        latest().triggerOnError(SpeechRecognizer.ERROR_LANGUAGE_UNAVAILABLE)
        runCurrent()
        assertEquals(listOf(true, false), created)
        latest().triggerOnResults(results("skip"))
        assertEquals("skip", first.await())
        val second = async { l.listen() }
        runCurrent()
        assertEquals(listOf(true, false, false), created)
        latest().triggerOnResults(results("repeat"))
        assertEquals("repeat", second.await())
    }

    @Test fun onlyFinalResultsCount() = runTest {
        val heard = async { listener().listen() }
        runCurrent()
        latest().triggerOnPartialResults(results("appr"))
        runCurrent()
        assertFalse(heard.isCompleted)
        latest().triggerOnResults(results("approve"))
        assertEquals("approve", heard.await())
    }

    @Test fun exclusiveFocusIsHeldWhileListeningAndReleased() = runTest {
        val heard = async { listener().listen() }
        runCurrent()
        val request = audio.lastAudioFocusRequest
        assertEquals(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_EXCLUSIVE, request.durationHint)
        assertNull(audio.lastAbandonedAudioFocusRequest)
        latest().triggerOnResults(results("approve"))
        heard.await()
        assertSame(request.audioFocusRequest, audio.lastAbandonedAudioFocusRequest)
        assertTrue(latest().isDestroyed)
    }

    @Test fun silenceTimesOutAndReleasesEverything() = runTest {
        val heard = async { listener().listen(timeoutMs = 8_000) }
        runCurrent()
        advanceTimeBy(8_001)
        assertNull(heard.await())
        assertTrue(latest().isDestroyed)
        assertTrue(audio.lastAbandonedAudioFocusRequest != null)
    }

    @Test fun stopEndsTheListen() = runTest {
        val l = listener()
        val heard = async { l.listen() }
        runCurrent()
        l.stop()
        assertNull(heard.await())
        assertTrue(latest().isDestroyed)
    }

    @Test fun cancellationReleasesEverything() = runTest {
        val job = launch { listener().listen() }
        runCurrent()
        job.cancel()
        runCurrent()
        assertTrue(latest().isDestroyed)
        assertTrue(audio.lastAbandonedAudioFocusRequest != null)
    }

    @Test fun aBluetoothHeadsetIsRoutedForTheListenAndRestored() = runTest {
        val headset = AudioDeviceInfoBuilder.newBuilder().setType(AudioDeviceInfo.TYPE_BLUETOOTH_SCO).build()
        audio.addAvailableCommunicationDevice(headset, false)
        val heard = async { listener().listen() }
        runCurrent()
        assertEquals(AudioDeviceInfo.TYPE_BLUETOOTH_SCO, audioManager.communicationDevice?.type)
        latest().triggerOnResults(results("approve"))
        heard.await()
        assertTrue(audioManager.communicationDevice?.type != AudioDeviceInfo.TYPE_BLUETOOTH_SCO)
    }

    private fun routed(route: (AudioManager) -> AndroidListener.Route) =
        AndroidListener(context, AudioFocusEvents(), main = EmptyCoroutineContext, route = route) { c, onDevice ->
            created += onDevice
            AndroidListener.createRecognizer(c, onDevice)
        }

    @Test fun aFailingRouteStillReleasesFocus() = runTest {
        // setCommunicationDevice throws when the headset dropped between listing and routing.
        val l = routed { throw IllegalArgumentException("device gone") }
        val heard = async { runCatching { l.listen() } }
        runCurrent()
        assertTrue(heard.await().isFailure)
        assertTrue(created.isEmpty())
        assertSame(audio.lastAudioFocusRequest.audioFocusRequest, audio.lastAbandonedAudioFocusRequest)
    }

    @Test fun aFailingRestoreStillReleasesFocus() = runTest {
        val l = routed { AndroidListener.Route { throw IllegalStateException("OEM") } }
        val heard = async { runCatching { l.listen() } }
        runCurrent()
        latest().triggerOnResults(results("approve"))
        assertTrue(heard.await().isFailure)
        assertSame(audio.lastAudioFocusRequest.audioFocusRequest, audio.lastAbandonedAudioFocusRequest)
    }

    @Test fun aStopBetweenTheOnDeviceFailureAndTheFallbackIsHonoured() = runTest {
        ShadowSpeechRecognizer.setIsOnDeviceRecognitionAvailable(true)
        val l = listener()
        val heard = async { l.listen() }
        runCurrent()
        latest().triggerOnError(SpeechRecognizer.ERROR_LANGUAGE_UNAVAILABLE)
        l.stop() // lands before the listen resumes into the fallback
        runCurrent()
        assertNull(heard.await())
        assertEquals(listOf(true), created)
    }

    @Test fun noHeadsetLeavesRoutingAlone() = runTest {
        val heard = async { listener().listen() }
        runCurrent()
        assertNull(audioManager.communicationDevice)
        latest().triggerOnResults(results("approve"))
        heard.await()
    }
}
