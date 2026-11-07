package nl.sander.aicockpit.jarvis.live

import android.os.SystemClock

/**
 * Startup steps that happen before the Live controller exists (wake detection,
 * the audio service taking over), kept per activation on the elapsed-realtime
 * clock so the controller can upload them with its own startup trace.
 */
object LiveStartupClock {
    private const val MAX_ACTIVATIONS = 8
    private val marks = LinkedHashMap<String, MutableList<Pair<String, Long>>>()

    @Synchronized
    fun mark(activationId: String, step: String, at: Long = SystemClock.elapsedRealtime()) {
        marks.getOrPut(activationId) { mutableListOf() }.add(step to at)
        while (marks.size > MAX_ACTIVATIONS) marks.remove(marks.keys.first())
    }

    @Synchronized
    fun drain(activationId: String): List<Pair<String, Long>> = marks.remove(activationId).orEmpty()
}
