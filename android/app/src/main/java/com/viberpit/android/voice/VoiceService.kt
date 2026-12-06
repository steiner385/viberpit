package com.viberpit.android.voice

import android.Manifest
import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.session.MediaSession
import android.media.session.PlaybackState
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.util.Log
import android.view.KeyEvent
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import androidx.core.content.IntentCompat
import com.viberpit.android.R
import com.viberpit.android.push.Channel
import com.viberpit.android.push.Channels
import com.viberpit.android.web.WebHostActivity
import kotlinx.coroutines.CoroutineExceptionHandler
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.SharingCommand
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.catch
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.firstOrNull
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.onCompletion
import kotlinx.coroutines.flow.shareIn
import kotlinx.coroutines.flow.takeWhile
import kotlinx.coroutines.launch

/**
 * The voice loop (or, in [VoiceMode.FollowOnly], just the watch) on the **active** server, as a
 * foreground service. One run = one [WatchSocket] connection, shared by every reader of it (the
 * voice loop, the service's own end detection, [VoiceRuntime.consumers]); the server allows two
 * sockets per token, so a run never opens a second one.
 *
 * Started only through [VoiceControl.start] (not exported). The type is `microphone|specialUse` in
 * [VoiceMode.Voice] and `specialUse` alone otherwise: API 34+ refuses the microphone type unless the
 * app is in the foreground, which is why the tile goes through [VoiceStartActivity].
 *
 * Nothing heard, spoken or received is logged.
 */
class VoiceService : Service() {
    private val main = Handler(Looper.getMainLooper())
    private val scope = CoroutineScope(
        SupervisorJob() + Dispatchers.Main.immediate + CoroutineExceptionHandler { context, e ->
            // The class only: a message could carry server text.
            Log.w(TAG, "voice run failed: ${e.javaClass.simpleName}")
            val failed = context[Job]
            if (Looper.myLooper() == Looper.getMainLooper()) onRunFailed(failed) else main.post { onRunFailed(failed) }
        },
    )
    private val runtime: VoiceRuntime by lazy { VoiceControl.runtime(applicationContext) }

    private var run: Job? = null

    /** The run now in charge (tests compare it across restarts). */
    internal val currentRun: Job? get() = run
    private var runMode: VoiceMode? = null
    private var lastStartId = 0
    private var ended = false

    @Volatile private var session: VoiceSession? = null

    /** The headset button's session, present only while the voice loop runs. */
    internal var mediaSession: MediaSession? = null
        private set

    /** HEADSETHOOK / MEDIA_PLAY_PAUSE → the running loop's push-to-talk, when it has something to talk back to. */
    internal val headset = HeadsetCallback(
        hasTarget = { session?.hasTarget() == true },
        pushToTalk = { session?.pushToTalk() },
    )

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        Channels.ensure(this)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        lastStartId = startId
        ended = false
        val mode = intent?.takeIf { it.action == ACTION_START }?.getStringExtra(EXTRA_MODE)
            ?.let { name -> VoiceMode.entries.firstOrNull { it.name == name } }
            ?.takeIf { it != VoiceMode.Off }
        val title = intent?.getStringExtra(EXTRA_TITLE)
        val mic = mode == VoiceMode.Voice && hasMicrophone()
        // First, always: a startForegroundService() that never reaches startForeground() crashes the app.
        val foreground = goForeground(mode ?: VoiceMode.FollowOnly, title, mic)
        when {
            foreground == null -> {
                ended = true
                shutDown()
            }
            mode == null -> stopQuietly()
            mode == VoiceMode.Voice && !mic -> end(VoiceNotice.Permissions)
            mode == VoiceMode.Voice && foreground != mic -> end(VoiceNotice.MicrophoneRefused)
            mode != runMode -> restart(mode)
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        scope.cancel()
        releaseMedia()
        session = null
        runMode = null
        VoiceControl.report(VoiceMode.Off)
        VoiceControl.serviceGone(this)
        super.onDestroy()
    }

    private fun hasMicrophone(): Boolean =
        ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    /**
     * Returns whether the microphone type was taken, or null when the service could not go to the
     * foreground at all. A refused microphone type (API 34+, app not eligible) falls back to
     * `specialUse` so the start is still honoured, then stops with a notice.
     */
    @SuppressLint("InlinedApi")
    private fun goForeground(mode: VoiceMode, title: String?, mic: Boolean): Boolean? {
        val notification = ongoing(mode, title)
        if (mic) {
            try {
                ServiceCompat.startForeground(this, NOTIFICATION_ID, notification, MIC_TYPES)
                return true
            } catch (_: SecurityException) {
                // Fall through to specialUse alone.
            }
        }
        return try {
            ServiceCompat.startForeground(this, NOTIFICATION_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
            false
        } catch (e: RuntimeException) {
            Log.w(TAG, "could not go to the foreground: ${e.javaClass.simpleName}")
            null
        }
    }

    /**
     * A run's coroutine failed. Ends the service only when [failed] is still the current run: a
     * failure reported late for a run a newer start already replaced must not kill the new one.
     */
    internal fun onRunFailed(failed: Job?) {
        if (failed == null || failed !== run) return
        end(VoiceNotice.Disconnected)
    }

    private fun restart(mode: VoiceMode) {
        runMode = mode
        val previous = run
        // LAZY, then start() once assigned: on Main.immediate the body runs inside launch() up to
        // its first suspension, so a run that fails before suspending (a cached DataStore read, then
        // a throwing support check) would reach onRunFailed while `run` still held the previous job,
        // and the failure would be dropped as stale — the service never stopped.
        val next = scope.launch(start = CoroutineStart.LAZY) {
            previous?.cancelAndJoin()
            val origin = when (val ready = VoiceControl.check(runtime)) {
                is VoiceControl.Ready.Refused -> return@launch end(ready.notice)
                is VoiceControl.Ready.Go -> ready.origin
            }
            if (runtime.support(origin) == VoiceSupport.ServerTooOld) return@launch end(VoiceNotice.ServerTooOld)
            watch(origin, mode)
        }
        run = next
        next.start()
    }

    private sealed interface Tap {
        class Frame(val frame: WatchFrame) : Tap

        data object End : Tap
    }

    /** One connection for the whole run; ends the service when the watch signs out or ends. */
    private suspend fun watch(origin: String, mode: VoiceMode) = coroutineScope {
        VoiceControl.report(mode)
        // Removing or switching the active server stops voice: it only ever runs on the active one.
        launch {
            runtime.servers.active.first { it?.origin != origin }
            stopQuietly()
        }
        val consumers = runtime.consumers(origin, mode)
        val readers = 1 + consumers.size + (if (mode == VoiceMode.Voice) 1 else 0)
        // A SharedFlow never completes, so the end of the watch travels as a Tap.End marker.
        val shared = runtime.frames(origin)
            .map<WatchFrame, Tap> { Tap.Frame(it) }
            .onCompletion { cause -> if (cause == null) emit(Tap.End) }
            .catch { emit(Tap.End) }
            .shareIn(this, StartWhenSubscribed(readers))
        val frames: Flow<WatchFrame> = shared.takeWhile { it is Tap.Frame }.map { (it as Tap.Frame).frame }

        consumers.forEach { consumer -> launch { consumer(frames) } }
        if (mode == VoiceMode.Voice) launch { speak(origin, frames) }
        val signedOut = frames.firstOrNull { it == WatchFrame.SignedOut } != null
        end(if (signedOut) VoiceNotice.SignIn else VoiceNotice.Disconnected)
    }

    private suspend fun speak(origin: String, frames: Flow<WatchFrame>) {
        val loop = runtime.session(origin, frames)
        session = loop
        val media = openMediaSession()
        try {
            when (loop.run()) {
                VoiceLoop.End.Stopped -> VoiceControl.followed.value?.let { followOnly(it.title) } ?: stopQuietly()
                VoiceLoop.End.SignedOut -> end(VoiceNotice.SignIn)
                VoiceLoop.End.FramesEnded -> end(VoiceNotice.Disconnected)
                VoiceLoop.End.RecognitionFailing -> end(VoiceNotice.RecognitionFailing)
            }
        } finally {
            if (session === loop) session = null
            if (media != null && mediaSession === media) releaseMedia()
            loop.close()
        }
    }

    /**
     * Best effort (no silent audio track, no remembered media-button receiver): on API 33 an
     * active `STATE_PLAYING` session receives the headset button; on API 36 the system only routes
     * it to a session that is playing audio, so there the button works while speech is playing.
     */
    private fun openMediaSession(): MediaSession? = try {
        MediaSession(this, "ViberPit voice").apply {
            setCallback(headset, main)
            setPlaybackState(
                PlaybackState.Builder()
                    .setActions(PlaybackState.ACTION_PLAY_PAUSE)
                    .setState(PlaybackState.STATE_PLAYING, PlaybackState.PLAYBACK_POSITION_UNKNOWN, 0f)
                    .build(),
            )
            isActive = true
        }.also { mediaSession = it }
    } catch (e: RuntimeException) {
        Log.w(TAG, "no media session: ${e.javaClass.simpleName}")
        null
    }

    private fun releaseMedia() {
        mediaSession?.let {
            it.isActive = false
            it.release()
        }
        mediaSession = null
    }

    /** Voice stopped while a session is followed: keep the watch, drop the microphone. */
    private fun followOnly(title: String) {
        if (ended) return
        if (goForeground(VoiceMode.FollowOnly, title, mic = false) == null) return stopQuietly()
        restart(VoiceMode.FollowOnly)
    }

    /** Stops and says why, in the same notification the service ran under. */
    private fun end(notice: VoiceNotice) {
        if (ended) return
        ended = true
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        getSystemService(NotificationManager::class.java)?.notify(NOTIFICATION_ID, noticeNotification(notice))
        shutDown()
    }

    private fun stopQuietly() {
        if (ended) return
        ended = true
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        shutDown()
    }

    private fun shutDown() {
        runMode = null
        session = null
        releaseMedia()
        VoiceControl.report(VoiceMode.Off)
        // Only this start: a newer start (already delivered) keeps the service.
        stopSelf(lastStartId)
        run?.cancel()
    }

    private fun ongoing(mode: VoiceMode, title: String?): Notification =
        NotificationCompat.Builder(this, Channel.VOICE.id)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(if (mode == VoiceMode.FollowOnly) following(title) else LISTENING)
            .setOngoing(true)
            .setSilent(true)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .setContentIntent(openApp())
            .addAction(R.drawable.ic_notification, "Stop", stopIntent())
            .build()

    private fun noticeNotification(notice: VoiceNotice): Notification =
        NotificationCompat.Builder(this, Channel.VOICE.id)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(notice(notice))
            .setAutoCancel(true)
            .setSilent(true)
            .setContentIntent(if (notice == VoiceNotice.Permissions) askPermissions() else openApp())
            .build()

    private fun openApp(): PendingIntent = PendingIntent.getActivity(
        this,
        0,
        Intent(this, WebHostActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
    )

    private fun askPermissions(): PendingIntent = PendingIntent.getActivity(
        this,
        0,
        VoiceStartActivity.intent(this).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
    )

    private fun stopIntent(): PendingIntent = PendingIntent.getBroadcast(
        this,
        0,
        Intent(this, VoiceStopReceiver::class.java).setAction(VoiceStopReceiver.ACTION_STOP),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
    )

    /** Starts sharing once [subscribers] readers are subscribed, so none misses the first frames. */
    private class StartWhenSubscribed(private val subscribers: Int) : SharingStarted {
        override fun command(subscriptionCount: StateFlow<Int>): Flow<SharingCommand> = flow {
            var started = false
            subscriptionCount.collect { count ->
                if (!started && count >= subscribers) {
                    started = true
                    emit(SharingCommand.START)
                }
            }
        }
    }

    companion object {
        private const val TAG = "VoiceService"
        const val ACTION_START = "com.viberpit.android.voice.action.START"
        const val EXTRA_MODE = "com.viberpit.android.voice.extra.MODE"
        const val EXTRA_TITLE = "com.viberpit.android.voice.extra.TITLE"
        const val NOTIFICATION_ID = 0x766f6963 // "voic"

        const val LISTENING = "Listening for ViberPit"

        // Inlined ints; ServiceCompat drops the type below API 29, and the manifest declares both bits.
        @SuppressLint("InlinedApi")
        private const val MIC_TYPES =
            ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE or ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE

        fun following(title: String?): String = "Following ${title?.takeIf { it.isNotBlank() } ?: "a session"}"

        fun notice(notice: VoiceNotice): String = when (notice) {
            VoiceNotice.NoServer -> "Choose a ViberPit server to use voice"
            VoiceNotice.SignIn -> "Sign in to ViberPit to use voice"
            VoiceNotice.TokenUnreadable -> "Voice stopped: this phone couldn't read its sign-in. Try again."
            VoiceNotice.Permissions -> "Allow the microphone and notifications to use voice"
            VoiceNotice.ServerTooOld -> "Server update needed for voice"
            VoiceNotice.Disconnected -> "Voice stopped: couldn't connect to the server"
            VoiceNotice.MicrophoneRefused -> "Voice couldn't use the microphone. Start it from the tile or the app."
            VoiceNotice.RecognitionFailing -> "Voice stopped: speech recognition isn't working on this phone."
        }

        fun startIntent(context: Context, mode: VoiceMode, title: String? = null): Intent =
            Intent(context, VoiceService::class.java)
                .setAction(ACTION_START)
                .putExtra(EXTRA_MODE, mode.name)
                .apply { title?.let { putExtra(EXTRA_TITLE, it) } }
    }
}

/** The notification's Stop. Not exported: reached only through the service's immutable PendingIntent. */
class VoiceStopReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action == ACTION_STOP) VoiceControl.stop(context)
    }

    companion object {
        const val ACTION_STOP = "com.viberpit.android.voice.action.STOP"
    }
}

/**
 * The headset button: one press (key down, not its repeats) is one push-to-talk. Other keys are
 * not ours, and neither is play/pause while the loop has nothing to talk back to: we return false
 * (decline it). Whether the framework then re-dispatches it to the user's music app is unverified.
 */
internal class HeadsetCallback(
    private val hasTarget: () -> Boolean,
    private val pushToTalk: () -> Unit,
) : MediaSession.Callback() {
    override fun onMediaButtonEvent(mediaButtonIntent: Intent): Boolean {
        val key = IntentCompat.getParcelableExtra(mediaButtonIntent, Intent.EXTRA_KEY_EVENT, KeyEvent::class.java) ?: return false
        if (key.keyCode != KeyEvent.KEYCODE_HEADSETHOOK && key.keyCode != KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE) return false
        if (!hasTarget()) return false
        if (key.action == KeyEvent.ACTION_DOWN && key.repeatCount == 0) pushToTalk()
        return true
    }
}
