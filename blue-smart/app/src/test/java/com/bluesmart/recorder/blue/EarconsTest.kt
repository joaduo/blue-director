package com.bluesmart.recorder.blue

import org.junit.Assert.assertEquals
import org.junit.Test

class EarconsTest {

    @Test fun takeStartedAndStoppedSelectTheVoiceServerSpecs() {
        val played = mutableListOf<BeepSpec>()
        val earcons = Earcons(playBeep = { played += it })
        earcons.takeStarted()
        earcons.takeStopped()
        assertEquals(
            listOf(BeepSynth.spec(BeepSynth.START), BeepSynth.spec(BeepSynth.STOP)),
            played,
        )
    }

    @Test fun takeStoppedReportsHowLongTheBeepSounds() {
        val earcons = Earcons(playBeep = {})
        assertEquals(
            BeepSynth.durationMs(BeepSynth.spec(BeepSynth.STOP)),
            earcons.takeStopped(),
        )
        val muted = Earcons(playBeep = {}, isMuted = { true })
        assertEquals(0L, muted.takeStopped())
    }

    @Test fun mutedDropsEveryEarcon() {
        val played = mutableListOf<BeepSpec>()
        var muted = false
        val earcons = Earcons(playBeep = { played += it }, isMuted = { muted })
        earcons.takeStarted()
        earcons.takeStopped()
        assertEquals(
            listOf(BeepSynth.spec(BeepSynth.START), BeepSynth.spec(BeepSynth.STOP)),
            played,
        )
        muted = true
        earcons.takeStarted()
        earcons.takeStopped()
        assertEquals(2, played.size)
    }

    @Test fun earconsAreSafeWithoutAudioHardware() {
        // Unit tests run on a stub android.jar: ToneGenerator and AudioTrack
        // throw on use — an Earcons must still build and its events no-op.
        val earcons = Earcons()
        earcons.takeStarted()
        earcons.takeStopped()
        earcons.limitWarning()
        earcons.replyArrived()
        earcons.noReply()
        earcons.release()
    }
}
