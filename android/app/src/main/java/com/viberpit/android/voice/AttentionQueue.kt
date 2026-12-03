package com.viberpit.android.voice

import com.viberpit.android.push.PushPayload

/**
 * Items waiting to be read aloud, oldest first. Only the kinds that need the user are accepted,
 * each keyed by its (non-null) tag: a same-tag offer replaces in place. [next] hands out the
 * head and remembers it as [current] until it is cleared, requeued or replaced by the next call.
 */
class AttentionQueue(private val clock: () -> Long = System::currentTimeMillis) {
    private class Entry(val item: PushPayload, val at: Long)

    private val waiting = ArrayDeque<Entry>()
    private var currentItem: PushPayload? = null

    /** The item last returned by [next] and not yet cleared or requeued; kept fresh on a same-tag offer. */
    val current: PushPayload? @Synchronized get() = currentItem

    val size: Int @Synchronized get() = waiting.size

    @Synchronized
    fun offer(item: PushPayload) {
        val tag = accepted(item) ?: return
        if (currentItem?.tag == tag) {
            currentItem = item
            return
        }
        val entry = Entry(item, clock())
        val i = waiting.indexOfFirst { it.item.tag == tag }
        if (i >= 0) {
            waiting[i] = entry
        } else {
            waiting.addLast(entry)
            if (waiting.size > MAX_ITEMS) waiting.removeFirst()
        }
    }

    /** True when the cleared item is the head: the one being handled, or else the first waiting. */
    @Synchronized
    fun clear(tag: String): Boolean {
        if (currentItem?.tag == tag) {
            currentItem = null
            return true
        }
        val i = waiting.indexOfFirst { it.item.tag == tag }
        if (i < 0) return false
        waiting.removeAt(i)
        return i == 0 && currentItem == null
    }

    @Synchronized
    fun next(): PushPayload? {
        currentItem = waiting.removeFirstOrNull()?.item
        return currentItem
    }

    /** Puts [item] (typically [current], skipped for now) back at the front. */
    @Synchronized
    fun requeueFront(item: PushPayload) {
        val tag = accepted(item) ?: return
        if (currentItem?.tag == tag) currentItem = null
        waiting.removeAll { it.item.tag == tag }
        waiting.addFirst(Entry(item, clock()))
        if (waiting.size > MAX_ITEMS) waiting.removeLast()
    }

    /** Drops waiting items older than 10 minutes: a stale card is not worth interrupting for. */
    @Synchronized
    fun expire(now: Long) {
        waiting.removeAll { now - it.at > MAX_AGE_MS }
    }

    private fun accepted(item: PushPayload): String? =
        item.tag?.takeIf { item.kind in KINDS }

    internal companion object {
        private const val MAX_ITEMS = 20

        /** How long an item stays worth reading out (also bounds push-to-talk's last item). */
        const val MAX_AGE_MS = 10L * 60 * 1000
        private val KINDS = setOf(PushPayload.PERMISSION_NEEDED, PushPayload.NEEDS_INPUT, PushPayload.DECISION_NEEDED)
    }
}
