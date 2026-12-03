package com.viberpit.android.widget

import android.content.Context
import android.util.Log
import androidx.test.core.app.ApplicationProvider
import androidx.work.Configuration
import androidx.work.NetworkType
import androidx.work.WorkInfo
import androidx.work.WorkManager
import androidx.work.testing.SynchronousExecutor
import androidx.work.testing.WorkManagerTestInitHelper
import com.viberpit.android.push.NotificationRenderer
import com.viberpit.android.push.PushMessageSink
import com.viberpit.android.voice.AndroidVoiceRuntime
import com.viberpit.android.voice.Phase
import com.viberpit.android.voice.SessionPhase
import com.viberpit.android.voice.VoiceMode
import com.viberpit.android.voice.WatchFrame
import com.viberpit.android.push.PushPayload
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.runBlocking
import okhttp3.mockwebserver.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import java.io.File
import java.util.UUID
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

@RunWith(RobolectricTestRunner::class)
class WidgetWorkTest {
    @get:Rule val tmp = TemporaryFolder()

    private val context: Context = ApplicationProvider.getApplicationContext()
    private val origin = "https://a.example.ts.net"
    private val refreshes = AtomicInteger()
    private var result: WidgetState = WidgetState.Counts(origin, "a.example.ts.net", WidgetCounts(1, 0, 0, "s1"), 5L, false)
    private var refreshFails: Exception? = null

    /** Set to hold the worker mid-fetch (RUNNING) until completed. */
    @Volatile private var gate: CompletableDeferred<Unit>? = null
    private val active = MutableStateFlow<String?>(origin)
    private lateinit var store: WidgetStore
    private val redraws = AtomicInteger()

    private val wm get() = WorkManager.getInstance(context)

    @Before fun setUp() {
        WorkManagerTestInitHelper.initializeTestWorkManager(
            context,
            Configuration.Builder().setExecutor(SynchronousExecutor()).setMinimumLoggingLevel(Log.DEBUG).build(),
        )
        store = WidgetStore.create(File(tmp.root, "w-${UUID.randomUUID()}.preferences_pb"), active)
        WidgetWork.placed = { true }
        WidgetWork.refresh = {
            refreshes.incrementAndGet()
            gate?.await()
            refreshFails?.let { throw it }
            result
        }
        WidgetWork.store = { store }
        WidgetWork.redraw = { redraws.incrementAndGet() }
        WidgetWork.activeOrigin = { active.value }
    }

    @After fun tearDown() {
        WidgetWork.resetForTests()
        PushMessageSink.current = PushMessageSink { _, _ -> }
    }

    private fun infos(name: String): List<WorkInfo> = wm.getWorkInfosForUniqueWork(name).get()

    private fun live(name: String) = infos(name).filter { !it.state.isFinished }

    private fun start(info: WorkInfo) {
        val driver = WorkManagerTestInitHelper.getTestDriver(context)!!
        driver.setAllConstraintsMet(info.id)
        driver.setInitialDelayMet(info.id)
    }

    private fun awaitState(id: java.util.UUID, done: (WorkInfo.State) -> Boolean): WorkInfo {
        val deadline = System.currentTimeMillis() + 5_000
        while (System.currentTimeMillis() < deadline) {
            val now = wm.getWorkInfoById(id).get()!!
            if (done(now.state)) return now
            Thread.sleep(10)
        }
        error("work did not reach the expected state")
    }

    private fun runToEnd(info: WorkInfo): WorkInfo {
        start(info)
        return awaitState(info.id) { it.isFinished }
    }

    private fun soon() = runBlocking { WidgetWork.refreshSoon(context) }

    @Test fun `periodic work is unique, every 30 min, needs a network, and KEEPs the existing one`() {
        WidgetWork.schedule(context)
        val first = live(WidgetWork.PERIODIC).single()
        assertEquals(NetworkType.CONNECTED, first.constraints.requiredNetworkType)
        assertEquals(TimeUnit.MINUTES.toMillis(30), first.periodicityInfo!!.repeatIntervalMillis)
        WidgetWork.schedule(context)
        val after = infos(WidgetWork.PERIODIC)
        assertEquals(listOf(first.id), after.map { it.id })
        assertEquals(WorkInfo.State.ENQUEUED, after.single().state)
    }

    @Test fun `three refreshSoon calls in a row make one fetch`() {
        soon()
        val first = infos(WidgetWork.REFRESH).single().id
        repeat(2) { soon() }
        // Coalesced, not replaced: the first request stands, its delay is not reset.
        val pending = infos(WidgetWork.REFRESH).single()
        assertEquals(first, pending.id)
        assertEquals(WorkInfo.State.ENQUEUED, pending.state)
        assertEquals(NetworkType.CONNECTED, pending.constraints.requiredNetworkType)
        assertEquals(3_000L, pending.initialDelayMillis)
        assertEquals(WorkInfo.State.SUCCEEDED, runToEnd(pending).state)
        assertEquals(1, refreshes.get())
        assertEquals(result, runBlocking { store.state.first() })
        assertEquals(1, redraws.get())
    }

    @Test fun `a call during a running fetch yields exactly one follow-up`() {
        gate = CompletableDeferred()
        soon()
        val running = infos(WidgetWork.REFRESH).single()
        start(running)
        awaitState(running.id) { it == WorkInfo.State.RUNNING }
        repeat(3) { soon() }
        // The running fetch is never cancelled; one follow-up waits behind it.
        val now = infos(WidgetWork.REFRESH)
        assertEquals(2, now.size)
        assertEquals(WorkInfo.State.RUNNING, now.single { it.id == running.id }.state)
        val followUp = now.single { it.id != running.id }
        assertEquals(WorkInfo.State.BLOCKED, followUp.state)

        gate!!.complete(Unit)
        assertEquals(WorkInfo.State.SUCCEEDED, awaitState(running.id) { it.isFinished }.state)
        awaitState(followUp.id) { it == WorkInfo.State.ENQUEUED }
        assertEquals(WorkInfo.State.SUCCEEDED, runToEnd(followUp).state)
        assertEquals(2, refreshes.get())
    }

    @Test fun `after a finished fetch a new call enqueues a new one`() {
        soon()
        val first = infos(WidgetWork.REFRESH).single()
        runToEnd(first)
        soon()
        val next = live(WidgetWork.REFRESH).single()
        assertTrue(next.id != first.id)
    }

    @Test fun `a WorkManager failure never escapes refreshSoon or the voice consumer`() = runBlocking {
        WidgetWork.workManager = { throw IllegalStateException("WorkManager is not initialized") }
        WidgetWork.refreshSoon(context)
        WidgetWork.watch(
            context,
            flowOf(
                WatchFrame.Status(SessionPhase("s1", "idle", Phase.NeedsYou)),
                WatchFrame.Status(SessionPhase("s2", "running", Phase.Working)),
            ),
        )
        WidgetWork.onPush(context, origin)
    }

    @Test fun `nothing is enqueued with no widget placed`() {
        WidgetWork.placed = { false }
        WidgetWork.schedule(context)
        soon()
        runBlocking { WidgetWork.onPush(context, origin) }
        assertEquals(emptyList<WorkInfo>(), infos(WidgetWork.PERIODIC))
        assertEquals(emptyList<WorkInfo>(), infos(WidgetWork.REFRESH))
    }

    @Test fun `with no app widget host, nothing reports a widget placed`() {
        WidgetWork.resetForTests()
        assertEquals(false, WidgetWork.placed(context))
    }

    @Test fun `cancel removes both`() {
        WidgetWork.schedule(context)
        soon()
        WidgetWork.cancel(context)
        assertEquals(emptyList<WorkInfo>(), live(WidgetWork.PERIODIC))
        assertEquals(emptyList<WorkInfo>(), live(WidgetWork.REFRESH))
    }

    @Test fun `the worker succeeds on every outcome, a failed refresh included`() {
        refreshFails = IllegalStateException("boom")
        soon()
        assertEquals(WorkInfo.State.SUCCEEDED, runToEnd(live(WidgetWork.REFRESH).single()).state)
        assertEquals(1, refreshes.get())
        assertEquals(WidgetState.NoCounts(origin), runBlocking { store.state.first() })
    }

    @Test fun `a push for the active origin refreshes soon, another origin's does not`() = runBlocking {
        WidgetWork.onPush(context, "https://other.example.ts.net")
        assertEquals(emptyList<WorkInfo>(), infos(WidgetWork.REFRESH))
        WidgetWork.onPush(context, origin)
        assertEquals(1, live(WidgetWork.REFRESH).size)
    }

    @Test fun `a delivered push reaches the widget through the installed sink`() {
        NotificationRenderer.install(context)
        PushMessageSink.current.deliver(origin, """{"title":"t","body":"b","kind":"turn_done"}""")
        val deadline = System.currentTimeMillis() + 5_000
        while (live(WidgetWork.REFRESH).isEmpty() && System.currentTimeMillis() < deadline) Thread.sleep(10)
        assertEquals(1, live(WidgetWork.REFRESH).size)
    }

    @Test fun `status and attention frames refresh soon, other frames do not`() = runBlocking {
        val frames = flowOf(
            WatchFrame.Connected,
            WatchFrame.Snapshot(emptyList()),
            WatchFrame.Reconnecting(1),
        )
        WidgetWork.watch(context, frames)
        assertEquals(emptyList<WorkInfo>(), infos(WidgetWork.REFRESH))

        WidgetWork.watch(context, flowOf(WatchFrame.Status(SessionPhase("s1", "idle", Phase.NeedsYou))))
        val afterStatus = live(WidgetWork.REFRESH).single()
        WidgetWork.cancel(context)
        WidgetWork.watch(context, flowOf(WatchFrame.Attention(PushPayload.parse("""{"title":"t","kind":"turn_done"}""")!!)))
        val afterAttention = live(WidgetWork.REFRESH).single()
        assertTrue(afterStatus.id != afterAttention.id)
    }

    @Test fun `the voice runtime's widget consumer reads the run's frames and opens no socket of its own`() = runBlocking {
        val server = MockWebServer()
        server.start()
        try {
            val serverOrigin = server.url("/").toString().trimEnd('/')
            var collected = 0
            val frames: Flow<WatchFrame> = flow {
                collected++
                emit(WatchFrame.Status(SessionPhase("s1", "running", Phase.Working)))
            }
            val consumers = AndroidVoiceRuntime(context).consumers(serverOrigin, VoiceMode.FollowOnly)
            assertEquals(2, consumers.size)
            consumers.last()(frames)
            assertEquals(1, collected)
            assertEquals(1, live(WidgetWork.REFRESH).size)
            assertEquals(0, server.requestCount)
        } finally {
            server.shutdown()
        }
    }
}
