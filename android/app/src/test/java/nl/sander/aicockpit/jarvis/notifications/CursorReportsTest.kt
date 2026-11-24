package nl.sander.aicockpit.jarvis.notifications

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class CursorReportsTest {
    @Test fun reportsAtOnceAfterQuietAndAtMostOncePerInterval() {
        val reports = CursorReports(5_000L)
        assertEquals(0L, reports.offer(1_000L))
        assertNull(reports.offer(1_001L)) // already on its way; it sends the latest cursor
        reports.sending(1_002L)
        assertEquals(4_000L, reports.offer(2_002L))
        assertNull(reports.offer(5_000L))
        reports.sending(6_002L)
        assertEquals(0L, reports.offer(60_000L))
    }

    @Test fun aBusyCallSendsTwelveReportsAMinute() {
        val reports = CursorReports(5_000L)
        var due: Long? = null
        var sent = 0
        for (now in 0L until 60_000L step 100L) {
            if (due != null && now >= due) { reports.sending(now); due = null; sent++ }
            reports.offer(now)?.let { due = now + it }
        }
        assertTrue("$sent", sent in 11..13)
    }

    @Test fun aClockThatJumpsBackNeverWaitsLongerThanTheInterval() {
        val reports = CursorReports(5_000L)
        reports.offer(100_000L); reports.sending(100_000L)
        assertEquals(5_000L, reports.offer(10L))
    }
}
