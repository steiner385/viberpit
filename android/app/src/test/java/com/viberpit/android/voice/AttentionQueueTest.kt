package com.viberpit.android.voice

import com.viberpit.android.push.PushPayload
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class AttentionQueueTest {
    private var now = 1_000_000L
    private val queue = AttentionQueue { now }

    private fun item(tag: String?, kind: String = PushPayload.PERMISSION_NEEDED, body: String = "b") =
        PushPayload(kind, "T", body, null, tag, "s", "p", null, false, null, null, false)

    private fun drain(): List<String?> = generateSequence { queue.next() }.map { it.tag }.toList()

    @Test fun fifo() {
        queue.offer(item("a")); queue.offer(item("b")); queue.offer(item("c"))
        assertEquals(listOf("a", "b", "c"), drain())
        assertNull(queue.next())
    }

    @Test fun sameTagReplacesInPlace() {
        queue.offer(item("a", body = "old")); queue.offer(item("b")); queue.offer(item("a", body = "new"))
        val first = queue.next()!!
        assertEquals("a", first.tag)
        assertEquals("new", first.body)
        assertEquals(listOf("b"), drain())
    }

    @Test fun capsAtTwentyDroppingOldest() {
        (1..25).forEach { queue.offer(item("t$it")) }
        val tags = drain()
        assertEquals(20, tags.size)
        assertEquals("t6", tags.first())
        assertEquals("t25", tags.last())
    }

    @Test fun onlyAttentionKindsAreAccepted() {
        queue.offer(item("a", kind = PushPayload.SESSION_ENDED))
        queue.offer(item("b", kind = PushPayload.CLEAR))
        queue.offer(item("c", kind = ""))
        queue.offer(item("d", kind = PushPayload.NEEDS_INPUT))
        queue.offer(item("e", kind = PushPayload.DECISION_NEEDED))
        queue.offer(item(null))
        assertEquals(listOf("d", "e"), drain())
    }

    @Test fun clearReportsWhetherItWasTheHead() {
        queue.offer(item("a")); queue.offer(item("b"))
        assertFalse(queue.clear("b"))
        assertTrue(queue.clear("a"))
        assertFalse(queue.clear("zzz"))
        assertNull(queue.next())
    }

    @Test fun clearOfTheItemBeingHandledIsTheHead() {
        queue.offer(item("a")); queue.offer(item("b"))
        assertEquals("a", queue.next()!!.tag)
        assertEquals("a", queue.current?.tag)
        assertFalse(queue.clear("b"))
        assertTrue(queue.clear("a"))
        assertNull(queue.current)
    }

    @Test fun requeueFrontPutsItBackAtTheFront() {
        queue.offer(item("a")); queue.offer(item("b"))
        val a = queue.next()!!
        queue.requeueFront(a)
        assertNull(queue.current)
        assertEquals(listOf("a", "b"), drain())
    }

    @Test fun requeueFrontDoesNotDuplicate() {
        queue.offer(item("a")); queue.offer(item("b"))
        queue.requeueFront(item("b"))
        assertEquals(listOf("b", "a"), drain())
    }

    @Test fun expireDropsOldItemsOnly() {
        queue.offer(item("old"))
        now += 9 * 60_000L
        queue.offer(item("fresh"))
        now += 2 * 60_000L // old is 11 min, fresh 2 min
        queue.expire(now)
        assertEquals(listOf("fresh"), drain())
    }

    @Test fun expireIsExactlyTenMinutes() {
        queue.offer(item("a"))
        queue.expire(now + 10 * 60_000L)
        assertEquals(1, queue.size)
        queue.expire(now + 10 * 60_000L + 1)
        assertEquals(0, queue.size)
    }

    @Test fun replacingRefreshesTheTimestamp() {
        queue.offer(item("a"))
        now += 9 * 60_000L
        queue.offer(item("a", body = "again"))
        queue.expire(now + 5 * 60_000L)
        assertEquals(1, queue.size)
    }

    /** A requeued item keeps its arrival time: requeueing over and over never makes it immortal. */
    @Test fun requeueFrontKeepsTheOriginalArrivalTime() {
        queue.offer(item("a"))
        repeat(4) {
            now += 3 * 60_000L
            queue.requeueFront(queue.next()!!)
        }
        queue.expire(now)
        assertEquals(0, queue.size)
    }

    @Test fun hasSessionSeesWaitingAndCurrentItems() {
        queue.offer(PushPayload(PushPayload.PERMISSION_NEEDED, "T", "b", null, "a", "s1", "p", null, false, null, null, false))
        queue.offer(PushPayload(PushPayload.PERMISSION_NEEDED, "T", "b", null, "b", "s2", "p", null, false, null, null, false))
        queue.next()
        assertTrue(queue.hasSession("s1"))
        assertTrue(queue.hasSession("s2"))
        assertFalse(queue.hasSession("s3"))
    }

    @Test fun sizeCountsWaitingItemsOnly() {
        queue.offer(item("a")); queue.offer(item("b"))
        assertEquals(2, queue.size)
        queue.next()
        assertEquals(1, queue.size)
    }
}
