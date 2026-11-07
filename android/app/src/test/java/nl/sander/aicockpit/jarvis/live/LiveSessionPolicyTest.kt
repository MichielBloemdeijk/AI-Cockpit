package nl.sander.aicockpit.jarvis.live

import org.junit.Assert.*
import org.junit.Test

class LiveSessionPolicyTest {
    @Test fun liveEventsRequireStartedAndRecordUsage() {
        var s = LiveEventState()
        s = reduceLiveEvent(s, "{\"type\":\"session.started\"}")
        assertTrue(s.started)
        s = reduceLiveEvent(s, "{\"type\":\"session.closed\",\"duration\":12.5}")
        assertTrue(s.closed); assertEquals(12.5, s.usageSeconds!!, 0.01)
    }
    @Test fun idleCloseWaitsForPendingExchangeAndPlayback() {
        val p = LiveSessionPolicy(); p.listeningChanged(true, 0); p.exchangeStarted(1)
        assertFalse(p.shouldClose(60_000))
        assertFalse(p.shouldClose(120_000)); p.exchangeFinished(120_000)
        assertFalse(p.shouldClose(179_999)); assertTrue(p.shouldClose(180_000))
        p.playbackChanged(true, 180_000); assertFalse(p.shouldClose(240_000))
    }

    @Test fun activationAudioFlowsOnceBeforeNewMicrophoneFrames() {
        val buffer = LiveActivationAudioBuffer(maxSamples = 8)
        assertTrue(buffer.begin("a-1", shortArrayOf(1, 2, 3)))
        assertTrue(buffer.append("a-1", shortArrayOf(4, 5), 2))
        assertTrue(buffer.requestRecorderRelease("a-1"))
        buffer.markRecorderReleased("a-1")
        assertTrue(buffer.claim("a-1"))

        val firstWebRtcFrame = shortArrayOf(6, 7)
        assertTrue(buffer.replaceWithQueued(firstWebRtcFrame))
        assertArrayEquals(shortArrayOf(1, 2), firstWebRtcFrame)
        val secondWebRtcFrame = shortArrayOf(8, 9, 10)
        assertTrue(buffer.replaceWithQueued(secondWebRtcFrame))
        assertArrayEquals(shortArrayOf(3, 4, 5), secondWebRtcFrame)
    }

    @Test fun activationAudioHoldsWebRtcFramesUntilReadinessClaimsTheQueue() {
        val buffer = LiveActivationAudioBuffer(maxSamples = 8)
        assertTrue(buffer.begin("a-ready", shortArrayOf(1, 2)))
        assertTrue(buffer.requestRecorderRelease("a-ready"))
        buffer.markRecorderReleased("a-ready")

        val beforeReady = shortArrayOf(3, 4)
        assertTrue(buffer.holdPendingWebRtc(beforeReady))
        assertArrayEquals(shortArrayOf(0, 0), beforeReady)
        assertEquals(4, buffer.queuedSamples())

        assertTrue(buffer.claim("a-ready"))
        val afterReady = shortArrayOf(5, 6)
        assertTrue(buffer.replaceWithQueued(afterReady))
        assertArrayEquals(shortArrayOf(1, 2), afterReady)
    }

    @Test fun activationAudioOverflowIsBoundedAndCannotBeClaimed() {
        val buffer = LiveActivationAudioBuffer(maxSamples = 3)
        assertTrue(buffer.begin("a-2", shortArrayOf(1, 2)))
        assertFalse(buffer.append("a-2", shortArrayOf(3, 4), 2))
        assertTrue(buffer.overflowed)
        assertEquals(0, buffer.queuedSamples())
        assertFalse(buffer.requestRecorderRelease("a-2"))
    }

    @Test fun activationAudioCatchesUpOnlyThroughConfidentSilence() {
        val buffer = LiveActivationAudioBuffer(
            maxSamples = 20,
            targetBacklogSamples = 2,
            retainedSilenceSamples = 2,
        )
        assertTrue(buffer.begin("a-3", ShortArray(8)))
        assertTrue(buffer.requestRecorderRelease("a-3"))
        buffer.markRecorderReleased("a-3")
        assertTrue(buffer.claim("a-3"))

        val first = ShortArray(2)
        assertTrue(buffer.replaceWithQueued(first))
        assertEquals(8, buffer.queuedSamples())
        val second = ShortArray(2)
        assertTrue(buffer.replaceWithQueued(second))
        assertEquals(2, buffer.queuedSamples())
    }

    @Test fun activationAudioPreservesUninterruptedQuietSpeech() {
        val buffer = LiveActivationAudioBuffer(
            maxSamples = 20,
            targetBacklogSamples = 2,
            retainedSilenceSamples = 2,
        )
        assertTrue(buffer.begin("a-4", ShortArray(8) { 64 }))
        assertTrue(buffer.requestRecorderRelease("a-4"))
        buffer.markRecorderReleased("a-4")
        assertTrue(buffer.claim("a-4"))

        val frame = ShortArray(2) { 64 }
        assertTrue(buffer.replaceWithQueued(frame))
        assertArrayEquals(shortArrayOf(64, 64), frame)
        assertEquals(8, buffer.queuedSamples())
    }

    private fun noisyFrames(frames: Int, level: Int, frameSamples: Int = 4): ShortArray =
        ShortArray(frames * frameSamples) { index -> (if (index % 2 == 0) level else -level).toShort() }

    private fun claimedBuffer(initial: ShortArray, id: String = "a-room") = LiveActivationAudioBuffer(
        maxSamples = 400, targetBacklogSamples = 4, retainedSilenceSamples = 4, frameSamples = 4, preRollSamples = 4,
    ).also { buffer ->
        assertTrue(buffer.begin(id, initial))
        assertTrue(buffer.requestRecorderRelease(id))
        buffer.markRecorderReleased(id)
        assertTrue(buffer.claim(id))
    }

    @Test fun wakeWindowDropsTheLeadInBeforeSpeechButKeepsAPreRoll() {
        // Six quiet frames (room noise), then speech: keep one pre-roll frame before it.
        val buffer = claimedBuffer(noisyFrames(6, 30) + noisyFrames(3, 2_000))

        assertEquals(16, buffer.queuedSamples())
        val first = ShortArray(4)
        assertTrue(buffer.replaceWithQueued(first))
        assertArrayEquals(shortArrayOf(30, -30, 30, -30), first)
    }

    @Test fun wakeWindowThatStartsWithSpeechIsKeptWhole() {
        val buffer = claimedBuffer(noisyFrames(3, 2_000) + noisyFrames(3, 30))
        assertEquals(24, buffer.queuedSamples())
    }

    @Test fun quietWakeWindowWithoutSpeechIsKeptWhole() {
        val buffer = claimedBuffer(noisyFrames(6, 30))
        assertEquals(24, buffer.queuedSamples())
    }

    @Test fun catchUpSkipsRoomNoiseButNotSpeech() {
        // The room's noise (level 100) is far above digital silence; the old fixed threshold kept it all.
        val buffer = claimedBuffer(noisyFrames(2, 100) + noisyFrames(2, 2_000) + noisyFrames(6, 100))
        repeat(4) { assertTrue(buffer.replaceWithQueued(noisyFrames(1, 100))) }
        val before = buffer.queuedSamples()
        repeat(3) { assertTrue(buffer.replaceWithQueued(noisyFrames(1, 100))) }
        assertTrue("backlog should shrink through room noise", buffer.queuedSamples() < before)

        val speech = claimedBuffer(noisyFrames(2, 100) + noisyFrames(8, 2_000), id = "a-speech")
        repeat(6) { assertTrue(speech.replaceWithQueued(noisyFrames(1, 2_000))) }
        // One pre-roll frame plus eight speech frames; continuous speech is never skipped.
        assertEquals(36, speech.queuedSamples())
    }
}
