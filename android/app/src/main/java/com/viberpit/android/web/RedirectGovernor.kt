package com.viberpit.android.web

/**
 * Bounds the main-frame backstop. Bounces (off-origin loads that skipped shouldOverrideUrlLoading)
 * within [windowMs] escalate: recover to the last good page, then the server root once, then halt.
 * A Custom Tab opens only for the first bounce of a burst. A quiet period resets the count.
 */
class RedirectGovernor(private val windowMs: Long = 10_000, private val maxBeforeRoot: Int = 2) {
    enum class Action { RecoverLastGood, Root, Halt }

    data class Step(val action: Action, val openTab: Boolean)

    private val bounces = ArrayDeque<Long>()
    private var halted = false

    fun onBounce(nowMs: Long): Step {
        if (halted) return Step(Action.Halt, openTab = false)
        while (bounces.isNotEmpty() && nowMs - bounces.first() > windowMs) bounces.removeFirst()
        bounces.addLast(nowMs)
        val n = bounces.size
        return when {
            n <= maxBeforeRoot -> Step(Action.RecoverLastGood, openTab = n == 1)
            n == maxBeforeRoot + 1 -> Step(Action.Root, openTab = false)
            else -> {
                halted = true
                Step(Action.Halt, openTab = false)
            }
        }
    }
}
