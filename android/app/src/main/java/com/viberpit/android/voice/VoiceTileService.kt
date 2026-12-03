package com.viberpit.android.voice

import android.app.PendingIntent
import android.content.Intent
import android.os.Build
import android.service.quicksettings.Tile
import android.service.quicksettings.TileService
import android.util.Log
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.MainScope
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch

/**
 * The Quick Settings tile: On while [VoiceMode.Voice] runs; a click toggles voice. It never starts
 * the microphone service itself (API 34+ refuses that from a tile): turning on opens the
 * translucent [VoiceStartActivity], which starts it from the foreground. A locked phone is
 * unlocked first. Unavailable, "Server update needed", when the active server has no
 * `nativeApp.voiceWatch`.
 *
 * Exported only behind `BIND_QUICK_SETTINGS_TILE` (the system binds it).
 */
class VoiceTileService : TileService() {
    data class Look(val state: Int, val subtitle: String?)

    private var listening: CoroutineScope? = null

    @Volatile private var support = VoiceSupport.Unknown

    /** How a click opens [VoiceStartActivity]; tests replace it (Robolectric has no tile host). */
    internal var opener: (Intent) -> Unit = ::collapseTo

    override fun onStartListening() {
        super.onStartListening()
        listening?.cancel()
        val scope = MainScope().also { listening = it }
        val supportFlow = MutableStateFlow(support)
        scope.launch { readSupport { supportFlow.value = it } }
        scope.launch {
            combine(VoiceControl.mode, supportFlow) { mode, s ->
                support = s
                look(mode, s)
            }.collect(::show)
        }
    }

    override fun onStopListening() {
        listening?.cancel()
        listening = null
        super.onStopListening()
    }

    override fun onDestroy() {
        listening?.cancel()
        listening = null
        super.onDestroy()
    }

    override fun onClick() {
        super.onClick()
        if (VoiceControl.mode.value == VoiceMode.Voice) {
            VoiceControl.stop(this)
            return
        }
        if (support == VoiceSupport.ServerTooOld) return
        val open = Runnable { opener(VoiceStartActivity.intent(this)) }
        if (isLocked) unlockAndRun(open) else open.run()
    }

    /** The cached answer for the active server first (no flicker), then the server's own. */
    private suspend fun readSupport(publish: (VoiceSupport) -> Unit) {
        try {
            val runtime = VoiceControl.runtime(applicationContext)
            val origin = runtime.servers.active.first()?.origin ?: return publish(VoiceSupport.Unknown)
            cache[origin]?.let(publish)
            val fresh = runtime.support(origin)
            // Unknown (offline, 5xx) never overwrites a definite answer.
            if (fresh != VoiceSupport.Unknown) cache[origin] = fresh
            publish(cache[origin] ?: fresh)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            Log.w(TAG, "tile support read failed: ${e.javaClass.simpleName}")
        }
    }

    private fun show(look: Look) {
        val tile = qsTile ?: return
        tile.state = look.state
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) tile.subtitle = look.subtitle
        tile.updateTile()
    }

    private fun collapseTo(intent: Intent) {
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            startActivityAndCollapse(
                PendingIntent.getActivity(this, 0, intent, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE),
            )
        } else {
            @Suppress("DEPRECATION", "StartActivityAndCollapseDeprecated")
            startActivityAndCollapse(intent)
        }
    }

    companion object {
        private const val TAG = "VoiceTileService"
        const val SERVER_UPDATE_NEEDED = "Server update needed"

        private val cache = java.util.concurrent.ConcurrentHashMap<String, VoiceSupport>()

        internal fun forgetSupport() = cache.clear()

        fun look(mode: VoiceMode, support: VoiceSupport): Look = when {
            // Voice already on stays stoppable whatever the server says.
            mode == VoiceMode.Voice -> Look(Tile.STATE_ACTIVE, null)
            support == VoiceSupport.ServerTooOld -> Look(Tile.STATE_UNAVAILABLE, SERVER_UPDATE_NEEDED)
            else -> Look(Tile.STATE_INACTIVE, null)
        }
    }
}
