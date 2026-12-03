package com.viberpit.android.voice

import android.Manifest
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.content.ContextCompat
import com.viberpit.android.auth.DeviceApi
import com.viberpit.android.auth.DeviceAuth
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TokenLookup
import com.viberpit.android.push.ActionClient
import com.viberpit.android.server.ServerStore
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import okhttp3.OkHttpClient
import java.util.concurrent.TimeUnit

/** What [VoiceService] is doing. */
enum class VoiceMode {
    Off,

    /** The voice loop: reads out what needs the user and listens for the answer (microphone). */
    Voice,

    /** A session is followed but voice is off: the watch runs, the microphone does not. */
    FollowOnly,
}

/** Whether a server serves the device watch (`nativeApp.voiceWatch` in `GET /api/config`). */
enum class VoiceSupport { Supported, ServerTooOld, Unknown }

/** Why voice stopped or would not start; [VoiceService.notice] has the copy. */
enum class VoiceNotice { NoServer, SignIn, TokenUnreadable, Permissions, MicrophoneRefused, ServerTooOld, Disconnected }

/** A running voice loop as the service holds it ([VoiceLoop] plus the adapters it owns). */
interface VoiceSession {
    suspend fun run(): VoiceLoop.End

    fun pushToTalk()

    fun close()
}

/** Everything voice reaches outside its own classes; [VoiceControl.runtime] swaps it in tests. */
interface VoiceRuntime {
    val servers: ServerStore
    val tokens: DeviceTokenStore

    suspend fun support(origin: String): VoiceSupport

    /** The device watch for [origin]: one connection per collection (the service collects it once per run). */
    fun frames(origin: String): Flow<WatchFrame>

    fun session(origin: String, frames: Flow<WatchFrame>): VoiceSession

    /**
     * Readers of a run's shared watch besides the voice loop (the progress notifier). Each gets the
     * run's one connection; the socket opens only once all of them (and the loop) are subscribed.
     */
    fun consumers(origin: String, mode: VoiceMode): List<suspend (Flow<WatchFrame>) -> Unit> = emptyList()
}

internal class AndroidVoiceRuntime(context: Context) : VoiceRuntime {
    private val app = context.applicationContext

    override val servers: ServerStore get() = ServerStore.get(app)
    override val tokens: DeviceTokenStore get() = DeviceTokenStore.get(app)

    override suspend fun support(origin: String): VoiceSupport = VoiceControl.support(DeviceApi(DeviceAuth(tokens)), origin)

    override fun frames(origin: String): Flow<WatchFrame> =
        WatchSocket(origin, tokens, DeviceAuth(tokens), watchClient).frames()

    override fun session(origin: String, frames: Flow<WatchFrame>): VoiceSession {
        // One focus source per loop, shared by both adapters and the loop.
        val focus = AudioFocusEvents()
        val speaker = AndroidSpeaker(app, focus)
        val loop = VoiceLoop(
            frames = frames,
            speaker = speaker,
            listener = AndroidListener(app, focus),
            lock = AndroidLockState(app),
            performer = ActionClient(tokens, servers),
            focus = focus,
            origin = origin,
        )
        return object : VoiceSession {
            override suspend fun run(): VoiceLoop.End = loop.run()

            override fun pushToTalk() = loop.pushToTalk()

            override fun close() = speaker.close()
        }
    }

    private companion object {
        /** A long-lived socket: a connect timeout only (WatchSocket adds pings and drops redirects). */
        val watchClient: OkHttpClient = OkHttpClient.Builder().connectTimeout(10, TimeUnit.SECONDS).build()
    }
}

/**
 * Process-wide voice switch. [mode] is what [VoiceService] reports (Off whenever it is not
 * running); [start] and [stop] ask it to change.
 */
object VoiceControl {
    private val state = MutableStateFlow(VoiceMode.Off)
    val mode: StateFlow<VoiceMode> = state.asStateFlow()

    @Volatile internal var runtime: (Context) -> VoiceRuntime = ::AndroidVoiceRuntime

    internal val defaultForegroundStarter: (Context, Intent) -> Unit = { c, i -> ContextCompat.startForegroundService(c, i) }

    /** `startForegroundService`; tests swap it (Robolectric never refuses a background start). */
    @Volatile internal var foregroundStarter: (Context, Intent) -> Unit = defaultForegroundStarter

    internal fun report(mode: VoiceMode) {
        state.value = mode
    }

    /** The runtime permissions [VoiceMode.Voice] needs that are not granted. */
    fun missingPermissions(context: Context): List<String> {
        val needed = buildList {
            add(Manifest.permission.RECORD_AUDIO)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) add(Manifest.permission.POST_NOTIFICATIONS)
        }
        return needed.filter { ContextCompat.checkSelfPermission(context, it) != PackageManager.PERMISSION_GRANTED }
    }

    /**
     * Starts [mode] on the active server. [VoiceMode.Voice] without the microphone or notification
     * permission never starts: it opens [VoiceStartActivity] to ask, and returns false.
     *
     * Callers must be in the foreground (a visible activity): API 31+ refuses a foreground-service
     * start from the background (then this returns false and starts nothing), and API 34+ also
     * refuses the microphone type there.
     */
    fun start(context: Context, mode: VoiceMode, followTitle: String? = null): Boolean {
        require(mode != VoiceMode.Off) { "use stop()" }
        if (mode == VoiceMode.Voice && missingPermissions(context).isNotEmpty()) {
            val ask = VoiceStartActivity.intent(context)
            if (context !is Activity) ask.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            context.startActivity(ask)
            return false
        }
        return try {
            foregroundStarter(context, VoiceService.startIntent(context, mode, followTitle))
            true
        } catch (_: IllegalStateException) {
            // ForegroundServiceStartNotAllowedException (API 31+) and the pre-31 background-start refusal.
            false
        }
    }

    /** Stops the service whatever its mode; allowed from anywhere (no background-start limit). */
    fun stop(context: Context) {
        context.stopService(Intent(context, VoiceService::class.java))
    }

    sealed interface Ready {
        data class Go(val origin: String) : Ready

        data class Refused(val notice: VoiceNotice) : Ready
    }

    /** Voice runs on the active server only, and only with its device token. */
    suspend fun check(runtime: VoiceRuntime): Ready {
        val origin = runtime.servers.active.first()?.origin ?: return Ready.Refused(VoiceNotice.NoServer)
        return when (runtime.tokens.lookup(origin)) {
            TokenLookup.Absent -> Ready.Refused(VoiceNotice.SignIn)
            TokenLookup.Unavailable -> Ready.Refused(VoiceNotice.TokenUnreadable)
            is TokenLookup.Present -> Ready.Go(origin)
        }
    }

    /**
     * `nativeApp.voiceWatch` from `GET /api/config`. Only a readable config without the flag is
     * [VoiceSupport.ServerTooOld]; any failure (a 401 included, which this read never acts on) is
     * [VoiceSupport.Unknown].
     */
    suspend fun support(api: DeviceApi, origin: String): VoiceSupport = try {
        when (val r = api.config(origin)) {
            is DeviceApi.Outcome.Ok ->
                if (DeviceApi.nativeApp(r.json)?.optBoolean("voiceWatch", false) == true) VoiceSupport.Supported else VoiceSupport.ServerTooOld
            else -> VoiceSupport.Unknown
        }
    } catch (e: CancellationException) {
        throw e
    } catch (_: Exception) {
        VoiceSupport.Unknown
    }
}
