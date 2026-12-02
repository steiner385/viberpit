package com.viberpit.android.web

/**
 * At most one device-token revalidation (`GET /api/auth/me`) per [minIntervalMs]: the host
 * revalidates on create and on every resume, and a phone resumes far more often than a token is
 * revoked. Times are a monotonic clock (`SystemClock.elapsedRealtime()`). Main thread only.
 */
class RevalidationThrottle(private val minIntervalMs: Long = DEFAULT_INTERVAL_MS) {
    private var lastRunMs: Long? = null

    /** True when a revalidation should run now; records it as the last run. */
    fun shouldRun(nowMs: Long): Boolean {
        val last = lastRunMs
        if (last != null && nowMs >= last && nowMs - last < minIntervalMs) return false
        lastRunMs = nowMs
        return true
    }

    companion object {
        const val DEFAULT_INTERVAL_MS = 60_000L
    }
}
