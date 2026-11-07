package nl.sander.aicockpit.jarvis.live

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class LiveStartupTimingTest {
    @Test fun clockReturnsStepsOncePerActivationInOrder() {
        LiveStartupClock.mark("activation-a", "wake_detected", at = 100)
        LiveStartupClock.mark("activation-a", "listen_started", at = 140)
        LiveStartupClock.mark("activation-b", "listen_started", at = 150)

        assertEquals(listOf("wake_detected" to 100L, "listen_started" to 140L), LiveStartupClock.drain("activation-a"))
        assertEquals(emptyList<Pair<String, Long>>(), LiveStartupClock.drain("activation-a"))
        assertEquals(listOf("listen_started" to 150L), LiveStartupClock.drain("activation-b"))
    }

    @Test fun clockKeepsOnlyRecentActivations() {
        repeat(12) { index -> LiveStartupClock.mark("bounded-$index", "wake_detected", at = index.toLong()) }

        assertEquals(emptyList<Pair<String, Long>>(), LiveStartupClock.drain("bounded-0"))
        assertEquals(listOf("wake_detected" to 11L), LiveStartupClock.drain("bounded-11"))
        repeat(12) { index -> LiveStartupClock.drain("bounded-$index") }
    }

    @Test fun silenceAndComfortNoiseAreNotAudible() {
        assertFalse(isAudible(ByteArray(960)))
        assertFalse(isAudible(pcm(12, -40, 200, -300)))
    }

    @Test fun speechLevelSamplesOfEitherSignAreAudible() {
        assertTrue(isAudible(pcm(0, 0, 2_000)))
        assertTrue(isAudible(pcm(0, -2_000)))
        assertTrue(isAudible(pcm(Short.MIN_VALUE.toInt())))
    }

    private fun pcm(vararg samples: Int): ByteArray = ByteArray(samples.size * 2).also { bytes ->
        samples.forEachIndexed { index, sample ->
            bytes[index * 2] = (sample and 0xff).toByte()
            bytes[index * 2 + 1] = (sample shr 8).toByte()
        }
    }
}
