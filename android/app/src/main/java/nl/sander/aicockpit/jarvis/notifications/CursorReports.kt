package nl.sander.aicockpit.jarvis.notifications

/**
 * When to tell Jarvis how far this phone has read: at once after a quiet spell, then at most once per
 * interval with the latest value. One report per event was five writes a second during a call (plan 21).
 */
class CursorReports(private val intervalMs: Long = 5_000L) {
    private var lastSent: Long? = null
    private var scheduled = false

    /** The delay after which to report, or null when a report is already on its way. */
    @Synchronized
    fun offer(nowMs: Long): Long? {
        if (scheduled) return null
        scheduled = true
        val last = lastSent ?: return 0L
        return (last + intervalMs - nowMs).coerceIn(0L, intervalMs)
    }

    @Synchronized
    fun sending(nowMs: Long) {
        scheduled = false
        lastSent = nowMs
    }
}
