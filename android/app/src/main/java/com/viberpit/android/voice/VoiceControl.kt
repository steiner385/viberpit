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
import com.viberpit.android.widget.WidgetWork
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.getAndUpdate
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
enum class VoiceNotice { NoServer, SignIn, TokenUnreadable, Permissions, MicrophoneRefused, ServerTooOld, Disconnected, RecognitionFailing }

/** A running voice loop as the service holds it ([VoiceLoop] plus the adapters it owns). */
interface VoiceSession {
    suspend fun run(): VoiceLoop.End

    fun pushToTalk()

    /** Whether push-to-talk has something to talk back to ([VoiceLoop.hasTarget]); any thread. */
    fun hasTarget(): Boolean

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

    /**
     * In every mode: the progress line (a follow can be added to a running voice loop without a
     * restart), and the home-screen widget, which refreshes from the server on status/attention
     * frames (the run is on the active server) rather than opening a socket of its own.
     */
    override fun consumers(origin: String, mode: VoiceMode): List<suspend (Flow<WatchFrame>) -> Unit> = listOf(
        { frames -> ProgressNotifier.watch(app, origin, frames) },
        { frames -> WidgetWork.watch(app, frames) },
    )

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

            override fun hasTarget(): Boolean = loop.hasTarget()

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
 * running); [start] and [stop] ask it to change. [followed] is the one session followed on this
 * phone: the only copy, read by the service and [ProgressNotifier].
 */
object VoiceControl {
    private val state = MutableStateFlow(VoiceMode.Off)
    val mode: StateFlow<VoiceMode> = state.asStateFlow()

    private val follow = MutableStateFlow<Followed?>(null)
    val followed: StateFlow<Followed?> = follow.asStateFlow()

    @Volatile internal var runtime: (Context) -> VoiceRuntime = ::AndroidVoiceRuntime

    internal val defaultForegroundStarter: (Context, Intent) -> Unit = { c, i -> ContextCompat.startForegroundService(c, i) }

    /** `startForegroundService`; tests swap it (Robolectric never refuses a background start). */
    @Volatile internal var foregroundStarter: (Context, Intent) -> Unit = defaultForegroundStarter

    /**
     * The mode last asked for or reported, whichever came later: what follow/stop decide on. The
     * service reports [mode] only after its active-server check, so in that window [mode] is
     * still Off while a start is already on its way.
     */
    @Volatile private var intended = VoiceMode.Off

    internal fun report(mode: VoiceMode) {
        state.value = mode
        intended = mode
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
            intended = mode
            true
        } catch (_: IllegalStateException) {
            // ForegroundServiceStartNotAllowedException (API 31+) and the pre-31 background-start refusal.
            false
        }
    }

    /**
     * Turns voice off; allowed from anywhere. With a session followed, a running voice loop drops
     * to [VoiceMode.FollowOnly] (the service is already in the foreground, so a plain start reaches
     * it); otherwise the service stops.
     */
    fun stop(context: Context) {
        val followed = follow.value
        if (intended == VoiceMode.Voice && followed != null) {
            try {
                context.startService(VoiceService.startIntent(context, VoiceMode.FollowOnly, followed.title))
                intended = VoiceMode.FollowOnly
                return
            } catch (_: IllegalStateException) {
                // Not startable after all (the service just went away): stop instead.
            }
        }
        stopService(context)
    }

    /**
     * Turns the voice loop off and nothing else (the web's "Voice mode"): a follow-only watch
     * keeps running; a voice loop with a follow drops to [VoiceMode.FollowOnly], as in [stop].
     */
    fun stopVoice(context: Context) {
        if (intended != VoiceMode.FollowOnly) stop(context)
    }

    private fun stopService(context: Context) {
        intended = VoiceMode.Off
        context.stopService(Intent(context, VoiceService::class.java))
    }

    /**
     * Follows [sessionId] on [origin], replacing any earlier follow: added to a running (or
     * starting) voice loop, else [VoiceMode.FollowOnly] starts (so, like [start], callers must be
     * in the foreground). False, and no follow, when [origin] is not the active server or the
     * service could not start.
     */
    suspend fun follow(context: Context, origin: String, sessionId: String, title: String): Boolean {
        // The watch runs on the active server only; a page of another server cannot follow there.
        if (runtime(context).servers.active.first()?.origin != origin) return false
        val previous = follow.value
        follow.value = Followed(origin, sessionId, title, System.currentTimeMillis())
        if (intended == VoiceMode.Voice) return true
        if (start(context, VoiceMode.FollowOnly, title)) return true
        follow.value = previous
        return false
    }

    /** Ends the follow; the service stops too unless the voice loop is running. */
    fun unfollow(context: Context) {
        follow.value?.let { ProgressNotifier.cancel(context, it) }
        follow.value = null
        if (intended != VoiceMode.Voice) stopService(context)
    }

    /** [followed]'s session finished: the follow is over (unless a newer one replaced it). */
    internal fun followEnded(context: Context, followed: Followed) {
        if (follow.compareAndSet(followed, null) && intended != VoiceMode.Voice) stopService(context)
    }

    /** The service is gone: the follow ends with it, and so does its ongoing progress line. */
    internal fun serviceGone(context: Context) {
        follow.getAndUpdate { null }?.let { ProgressNotifier.cancel(context, it) }
    }

    internal fun setFollowForTests(followed: Followed?) {
        follow.value = followed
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
    suspend fun support(api: DeviceApi, origin: String): VoiceSupport = when (api.nativeAppFlag(origin, "voiceWatch")) {
        true -> VoiceSupport.Supported
        false -> VoiceSupport.ServerTooOld
        null -> VoiceSupport.Unknown
    }
}
