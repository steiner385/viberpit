package com.viberpit.android.widget

import android.appwidget.AppWidgetManager
import android.content.Context
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.viberpit.android.server.ServerStore
import com.viberpit.android.voice.WatchFrame
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.first
import java.util.concurrent.TimeUnit

/**
 * When the widget refreshes: a periodic job, and [refreshSoon] after a push or a voice-watch
 * frame. Nothing is scheduled while no widget is placed. Retries are WorkManager's alone: the
 * worker succeeds on every outcome, so a failing server never turns into a retry loop.
 */
object WidgetWork {
    const val PERIODIC = "viberpit-widget-periodic"
    const val REFRESH = "viberpit-widget-refresh"
    const val PERIOD_MINUTES = 30L

    /** A burst of pushes or frames inside this window makes one fetch. */
    const val REFRESH_DELAY_MS = 3_000L

    /** Whether any of this app's widgets is placed on a home screen. */
    @Volatile internal var placed: (Context) -> Boolean = ::anyPlaced

    /** One refresh ([WidgetRefresher.refresh]). */
    @Volatile internal var refresh: suspend (Context) -> WidgetState = ::refreshActive

    @Volatile internal var store: (Context) -> WidgetStore = WidgetStore::get

    private val noRedraw: suspend (Context) -> Unit = {}

    /** Redraws the placed widgets from [WidgetStore.state]; the Glance widget (Task 7) sets it. */
    @Volatile internal var redraw: suspend (Context) -> Unit = noRedraw

    @Volatile internal var activeOrigin: suspend (Context) -> String? = ::activeServer

    private val network = Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()

    /** The periodic refresh; an existing one is kept (its schedule is not reset). */
    fun schedule(context: Context) {
        if (!placed(context)) return
        val request = PeriodicWorkRequestBuilder<WidgetWorker>(PERIOD_MINUTES, TimeUnit.MINUTES)
            .setConstraints(network)
            .build()
        WorkManager.getInstance(context).enqueueUniquePeriodicWork(PERIODIC, ExistingPeriodicWorkPolicy.KEEP, request)
    }

    fun cancel(context: Context) {
        val wm = WorkManager.getInstance(context)
        wm.cancelUniqueWork(PERIODIC)
        wm.cancelUniqueWork(REFRESH)
    }

    /** One refresh shortly: each call replaces a pending one, so a burst makes one fetch. */
    fun refreshSoon(context: Context) {
        if (!placed(context)) return
        val request = OneTimeWorkRequestBuilder<WidgetWorker>()
            .setInitialDelay(REFRESH_DELAY_MS, TimeUnit.MILLISECONDS)
            .setConstraints(network)
            .build()
        WorkManager.getInstance(context).enqueueUniqueWork(REFRESH, ExistingWorkPolicy.REPLACE, request)
    }

    /**
     * A push was delivered for [origin]: the widget shows the active server only. Best effort: it
     * never stands in the way of the notification itself.
     */
    suspend fun onPush(context: Context, origin: String) {
        try {
            if (activeOrigin(context) == origin) refreshSoon(context)
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            // The next push or the periodic job refreshes instead.
        }
    }

    /**
     * The widget's reader of a voice run's watch (the run is always on the active server). A
     * `status` or `attention` frame means the server's counts may have moved, so the widget asks
     * the server again; it never derives counts from watch phases (they are not the badge rule)
     * and reads only the run's shared connection.
     */
    suspend fun watch(context: Context, frames: Flow<WatchFrame>) {
        frames.collect { frame ->
            if (frame is WatchFrame.Status || frame is WatchFrame.Attention) refreshSoon(context)
        }
    }

    private fun anyPlaced(context: Context): Boolean = try {
        val manager = AppWidgetManager.getInstance(context)
        manager != null && manager.getInstalledProvidersForPackage(context.packageName, null)
            .any { manager.getAppWidgetIds(it.provider).isNotEmpty() }
    } catch (_: RuntimeException) {
        // No widget service (or it is dying): treat as nothing placed.
        false
    }

    private suspend fun refreshActive(context: Context): WidgetState = WidgetRefresher.forContext(context).refresh()

    private suspend fun activeServer(context: Context): String? = ServerStore.get(context).active.first()?.origin


    internal fun resetForTests() {
        placed = ::anyPlaced
        refresh = ::refreshActive
        store = WidgetStore::get
        redraw = noRedraw
        activeOrigin = ::activeServer
    }
}

/** Runs one [WidgetRefresher.refresh], stores it and redraws. [Result.success] on every outcome. */
class WidgetWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {
    override suspend fun doWork(): Result {
        val app = applicationContext
        try {
            WidgetWork.store(app).put(WidgetWork.refresh(app))
            WidgetWork.redraw(app)
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            // Nothing to retry here: the next push, frame or period refreshes again.
        }
        return Result.success()
    }
}
