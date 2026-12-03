package com.viberpit.android.voice

import android.os.Looper
import com.viberpit.android.auth.DeviceToken
import com.viberpit.android.auth.DeviceTokenStore
import com.viberpit.android.auth.TestTokenStores
import com.viberpit.android.server.ServerStore
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.async
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.selects.select
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.emitAll
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.flow.receiveAsFlow
import kotlinx.coroutines.runBlocking
import org.junit.Assert.fail
import org.robolectric.Shadows.shadowOf
import java.io.File
import java.util.UUID
import java.util.concurrent.atomic.AtomicInteger

/** A [VoiceRuntime] with real stores on temp files, a scripted watch and a scripted voice loop. */
internal class FakeVoiceRuntime(dir: File) : VoiceRuntime {
    override val tokens: DeviceTokenStore = TestTokenStores.create(File(dir, "t-${UUID.randomUUID()}.preferences_pb"))
    override val servers: ServerStore = ServerStore.create(File(dir, "s-${UUID.randomUUID()}.preferences_pb"), tokens)

    var support: VoiceSupport = VoiceSupport.Supported

    /** Thrown by [support] when set: a run that fails outside the watch. */
    var supportFails: Exception? = null

    /** What the server sends; close it to end the watch. */
    val watch = Channel<WatchFrame>(Channel.UNLIMITED)
    var framesOpened = 0
    val sessions = mutableListOf<FakeSession>()

    override suspend fun support(origin: String): VoiceSupport {
        supportFails?.let { throw it }
        return support
    }

    /** Watches being collected now, and the most ever at once (the server allows two per token). */
    val liveWatches = AtomicInteger()
    val maxLiveWatches = AtomicInteger()

    /** Set to give each run one extra reader (as the progress notifier is); it records what it saw. */
    var withConsumer = false
    val consumed: MutableList<WatchFrame> = java.util.Collections.synchronizedList(mutableListOf())

    override fun frames(origin: String): Flow<WatchFrame> {
        framesOpened++
        return flow {
            maxLiveWatches.accumulateAndGet(liveWatches.incrementAndGet(), ::maxOf)
            try {
                emitAll(watch.receiveAsFlow())
            } finally {
                liveWatches.decrementAndGet()
            }
        }
    }

    override fun consumers(origin: String, mode: VoiceMode): List<suspend (Flow<WatchFrame>) -> Unit> =
        if (withConsumer) listOf { frames -> frames.collect { consumed += it } } else emptyList()

    override fun session(origin: String, frames: Flow<WatchFrame>): VoiceSession = FakeSession(frames).also { sessions += it }

    fun signIn(origin: String, active: Boolean = true) = runBlocking {
        servers.add(origin, "Test")
        if (active) servers.setActive(origin)
        tokens.put(origin, DeviceToken("dev1", "ccas2:secret"))
    }
}

/** Stands in for [VoiceLoop]: ends like it does on SignedOut / the end of the watch. */
internal class FakeSession(private val frames: Flow<WatchFrame>) : VoiceSession {
    @Volatile var pushes = 0
    @Volatile var closed = false

    /** Complete it to end the loop the way "stop" does ([VoiceLoop.End.Stopped]). */
    val stop = CompletableDeferred<Unit>()

    /** Complete it to end the loop with any other [VoiceLoop.End]. */
    val end = CompletableDeferred<VoiceLoop.End>()

    /** What [hasTarget] answers: whether the headset button has something to talk back to. */
    @Volatile var target = true

    override suspend fun run(): VoiceLoop.End = coroutineScope {
        val watching = async {
            var signedOut = false
            frames.collect { if (it == WatchFrame.SignedOut) signedOut = true }
            if (signedOut) VoiceLoop.End.SignedOut else VoiceLoop.End.FramesEnded
        }
        select {
            watching.onAwait { it }
            stop.onAwait {
                watching.cancel()
                VoiceLoop.End.Stopped
            }
            end.onAwait {
                watching.cancel()
                it
            }
        }
    }

    override fun pushToTalk() {
        pushes++
    }

    override fun hasTarget(): Boolean = target

    override fun close() {
        closed = true
    }
}

/** Runs the main looper until [condition] holds (DataStore answers on IO threads). */
internal fun awaitMain(timeoutMs: Long = 5_000, condition: () -> Boolean) {
    val deadline = System.currentTimeMillis() + timeoutMs
    while (System.currentTimeMillis() < deadline) {
        shadowOf(Looper.getMainLooper()).idle()
        if (condition()) return
        Thread.sleep(10)
    }
    shadowOf(Looper.getMainLooper()).idle()
    if (!condition()) fail("condition not met in ${timeoutMs}ms")
}
