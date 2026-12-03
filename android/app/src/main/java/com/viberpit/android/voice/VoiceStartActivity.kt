package com.viberpit.android.voice

import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.result.contract.ActivityResultContracts
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.launch

/**
 * Translucent, no UI of its own, not exported, not in Recents: the foreground moment that lets
 * [VoiceService] take the microphone type on API 34+ (a tile click alone does not). Asks for
 * `RECORD_AUDIO` / `POST_NOTIFICATIONS` when missing, refuses (with a toast) when there is no
 * active server or no device token, otherwise starts [VoiceMode.Voice] and finishes.
 */
class VoiceStartActivity : ComponentActivity() {
    private val ask = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
        if (VoiceControl.missingPermissions(this).isEmpty()) begin() else refuse(VoiceNotice.Permissions)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // Recreated mid-request: the permission result is redelivered to [ask].
        if (savedInstanceState != null) return
        val missing = VoiceControl.missingPermissions(this)
        if (missing.isEmpty()) begin() else ask.launch(missing.toTypedArray())
    }

    private fun begin() {
        lifecycleScope.launch {
            val ready = try {
                VoiceControl.check(VoiceControl.runtime(applicationContext))
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                VoiceControl.Ready.Refused(VoiceNotice.TokenUnreadable)
            }
            when (ready) {
                is VoiceControl.Ready.Go -> {
                    VoiceControl.start(this@VoiceStartActivity, VoiceMode.Voice)
                    finish()
                }
                is VoiceControl.Ready.Refused -> refuse(ready.notice)
            }
        }
    }

    private fun refuse(notice: VoiceNotice) {
        Toast.makeText(applicationContext, VoiceService.notice(notice), Toast.LENGTH_LONG).show()
        finish()
    }

    companion object {
        fun intent(context: Context): Intent = Intent(context, VoiceStartActivity::class.java)
    }
}
