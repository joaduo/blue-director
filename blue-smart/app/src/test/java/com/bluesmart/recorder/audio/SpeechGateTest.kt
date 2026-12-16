package com.bluesmart.recorder.audio

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayOutputStream

class SpeechGateTest {

    /** Raw PCM capture, no encoding. */
    private class PcmSink : TakeSink {
        val data = ByteArrayOutputStream()
        override val label = "pcm"
        override fun open(sampleRate: Int) {}
        override fun write(pcm: ByteArray, length: Int) = data.write(pcm, 0, length)
        override fun close(): Take = Take.BlobTake(data.toByteArray(), "audio/pcm")
    }

    private val sampleRate = 16_000
    /** 40 ms at 16 kHz 16-bit mono. */
    private val frameBytes = sampleRate * SpeechGate.FRAME_MS / 1000 * 2

    /** A square wave of ±[amplitude]: its RMS is amplitude / 32768. */
    private fun pcm(samples: Int, amplitude: Int): ByteArray {
        val out = ByteArray(samples * 2)
        for (i in 0 until samples) {
            val v = if (i % 4 < 2) amplitude else -amplitude
            out[i * 2] = (v and 0xFF).toByte()
            out[i * 2 + 1] = (v shr 8).toByte()
        }
        return out
    }

    private fun voiceFrame() = pcm(frameBytes / 2, 2_000) // RMS ≈ 0.061
    private fun silenceFrame() = ByteArray(frameBytes)

    private fun gate(sink: PcmSink, maxPauseMs: Int? = 1_000): SpeechGate {
        val gate = SpeechGate(sink, voiceRms = 0.02f, maxPauseMs = maxPauseMs)
        gate.open(sampleRate)
        return gate
    }

    @Test
    fun `pure silence never voices`() {
        val sink = PcmSink()
        val gate = gate(sink)
        repeat(10) { gate.write(silenceFrame(), frameBytes) }
        gate.close()
        assertFalse(gate.voiced)
    }

    @Test
    fun `a zero threshold keeps everything as voice`() {
        val sink = PcmSink()
        // Threshold off: the gate holds nothing back — the server decides.
        val gate = SpeechGate(sink, voiceRms = 0f, maxPauseMs = 1_000)
        gate.open(sampleRate)
        repeat(10) { gate.write(silenceFrame(), frameBytes) }
        gate.close()
        assertTrue(gate.voiced)
        assertEquals(frameBytes * 10, sink.data.size())
    }

    @Test
    fun `one loud frame voices`() {
        val sink = PcmSink()
        val gate = gate(sink)
        gate.write(silenceFrame(), frameBytes)
        gate.write(voiceFrame(), frameBytes)
        gate.close()
        assertTrue(gate.voiced)
    }

    @Test
    fun `every frame reports its rms`() {
        val sink = PcmSink()
        val gate = gate(sink)
        val rms = mutableListOf<Float>()
        gate.onFrame = { r, _ -> rms += r }
        gate.write(silenceFrame(), frameBytes)
        gate.write(voiceFrame(), frameBytes)
        gate.close()
        assertEquals(listOf(0f) + listOf(true), listOf(rms[0], rms[1] > 0.02f))
    }

    @Test
    fun `a pause within budget survives whole`() {
        val sink = PcmSink()
        val gate = gate(sink, maxPauseMs = 1_000)
        gate.write(voiceFrame(), frameBytes)
        repeat(20) { gate.write(silenceFrame(), frameBytes) } // 800 ms < 1000 ms
        gate.write(voiceFrame(), frameBytes)
        gate.close()
        assertEquals(frameBytes * 22, sink.data.size())
    }

    @Test
    fun `a pause over budget collapses to the pad`() {
        val sink = PcmSink()
        val gate = gate(sink, maxPauseMs = 1_000)
        gate.write(voiceFrame(), frameBytes)
        repeat(50) { gate.write(silenceFrame(), frameBytes) } // 2 s > 1000 ms
        gate.write(voiceFrame(), frameBytes)
        gate.close()
        // 1 voice + pad (200 ms = 5 frames) + 1 voice.
        assertEquals(frameBytes * 7, sink.data.size())
    }

    @Test
    fun `trim off keeps the whole pause`() {
        val sink = PcmSink()
        val gate = gate(sink, maxPauseMs = null)
        gate.write(voiceFrame(), frameBytes)
        repeat(50) { gate.write(silenceFrame(), frameBytes) }
        gate.write(voiceFrame(), frameBytes)
        gate.close()
        assertEquals(frameBytes * 52, sink.data.size())
    }

    @Test
    fun `trailing silence collapses on close`() {
        val sink = PcmSink()
        val gate = gate(sink, maxPauseMs = 1_000)
        gate.write(voiceFrame(), frameBytes)
        repeat(50) { gate.write(silenceFrame(), frameBytes) }
        gate.close()
        // 1 voice + the pad kept from the tail run.
        assertEquals(frameBytes * 6, sink.data.size())
    }

    @Test
    fun `a discard sink still reports every frame and keeps nothing`() {
        // The calibration meter: the gate analyzes, nothing is stored.
        val gate = SpeechGate(DiscardSink(), voiceRms = 0.02f, maxPauseMs = 0)
        gate.open(sampleRate)
        val rms = mutableListOf<Float>()
        gate.onFrame = { r, _ -> rms += r }
        repeat(10) { gate.write(silenceFrame(), frameBytes) }
        gate.write(voiceFrame(), frameBytes)
        assertEquals(11, rms.size)
        assertEquals(null, gate.close())
    }

    @Test
    fun `frames split across writes still align`() {
        val sink = PcmSink()
        val gate = gate(sink)
        // 3.5 voice frames in odd chunks — the tail logic must keep alignment.
        val pcm = ByteArray(frameBytes * 3 + frameBytes / 2)
        voiceFrame().copyInto(pcm, 0)
        voiceFrame().copyInto(pcm, frameBytes)
        voiceFrame().copyInto(pcm, frameBytes * 2)
        pcm(frameBytes / 4, 2_000).copyInto(pcm, frameBytes * 3)
        gate.write(pcm.copyOf(frameBytes / 3), frameBytes / 3)
        gate.write(pcm.copyOfRange(frameBytes / 3, pcm.size), pcm.size - frameBytes / 3)
        gate.close()
        assertTrue(gate.voiced)
        assertEquals(pcm.size, sink.data.size())
    }
}
