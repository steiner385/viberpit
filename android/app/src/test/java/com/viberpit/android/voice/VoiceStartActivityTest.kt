package com.viberpit.android.voice

import android.Manifest
import android.app.Application
import android.content.Intent
import android.provider.Settings
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

@RunWith(RobolectricTestRunner::class)
class VoiceStartActivityTest {
    private val app: Application = ApplicationProvider.getApplicationContext()

    @Test fun aDenialWithRationaleJustRefuses() {
        val missing = listOf(Manifest.permission.RECORD_AUDIO)
        assertEquals(VoiceStartActivity.Denial.Refuse, VoiceStartActivity.afterDenial(missing) { true })
    }

    @Test fun aPermanentDenialOffersTheSettingsPage() {
        val missing = listOf(Manifest.permission.RECORD_AUDIO, Manifest.permission.POST_NOTIFICATIONS)
        // Notifications may still be asked; the microphone may not: settings is the only way.
        val rationale = mapOf(Manifest.permission.RECORD_AUDIO to false, Manifest.permission.POST_NOTIFICATIONS to true)
        assertEquals(VoiceStartActivity.Denial.OpenSettings, VoiceStartActivity.afterDenial(missing) { rationale.getValue(it) })
    }

    @Test fun theSettingsIntentIsThisAppsDetailsPage() {
        val intent = VoiceStartActivity.settingsIntent(app)
        assertEquals(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, intent.action)
        assertEquals("package:${app.packageName}", intent.dataString)
        assertEquals(Intent.FLAG_ACTIVITY_NEW_TASK, intent.flags and Intent.FLAG_ACTIVITY_NEW_TASK)
    }
}
