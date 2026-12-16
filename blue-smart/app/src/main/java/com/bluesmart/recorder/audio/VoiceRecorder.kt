package com.bluesmart.recorder.audio

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Process
import com.bluesmart.recorder.log.EventLog
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Records raw PCM from a chosen input device into a [TakeSink]: a WAV file
 * (Recorder screen) or an encoded blob in memory (blue screen).
 * AudioRecord is used (instead of MediaRecorder) because setPreferredDevice()
 * gives explicit per-device routing, e.g. a Bluetooth SCO headset mic.
 */
class VoiceRecorder(private val context: Context) {

    companion object {
        /** Phone / wired mics: CD-ish quality. */
        val DEFAULT_RATES = intArrayOf(44100, 48000, 16000)
        /** Bluetooth call link: wideband (mSBC/LC3) or narrowband (CVSD). */
        val BLUETOOTH_RATES = intArrayOf(16000, 8000)
        /** Takes sent to the voice server: Whisper's rate first; both are valid for Opus. */
        val SPEECH_RATES = intArrayOf(16000, 48000)
        private const val CHANNEL_CONFIG = AudioFormat.CHANNEL_IN_MONO
        private const val ENCODING = AudioFormat.ENCODING_PCM_16BIT
    }

    private var audioRecord: AudioRecord? = null
    private var writer: Thread? = null
    private var sink: TakeSink? = null
    private var dataBytes = 0
    private var sampleRate = 44100
    @Volatile private var peak = 0

    /** Summary of a finished take. A peak of 0 means the OS silenced the mic.
     * [voiced] is the gate's voice verdict (false = pure silence); takes without
     * a gate fall back to "the mic produced signal". */
    data class Result(val take: Take, val seconds: Double, val peak: Int, val sampleRate: Int, val voiced: Boolean)
    private val running = AtomicBoolean(false)

    /**
     * Starts recording from [device] (null = system default) using
     * [audioSource] (e.g. MIC, or VOICE_COMMUNICATION for a Bluetooth call
     * link), trying [rates] in order until AudioRecord initializes. The PCM
     * goes to [sink]. Returns the sink's label for the take.
     */
    @SuppressLint("MissingPermission")
    fun start(
        device: AudioDeviceInfo?,
        audioSource: Int = MediaRecorder.AudioSource.MIC,
        rates: IntArray = DEFAULT_RATES,
        sink: TakeSink = WavFileSink(context),
    ): String {
        val (record, bufferSize) = rates.asSequence().mapNotNull { rate -> buildRecord(audioSource, rate) }.firstOrNull()
            ?: error("AudioRecord failed to initialize (source $audioSource, rates ${rates.joinToString()})")
        sampleRate = record.sampleRate
        if (device != null && !record.setPreferredDevice(device)) {
            EventLog.error(tag = EventLog.AUDIO, message = "setPreferredDevice rejected — recording from default input")
        }

        try {
            sink.open(sampleRate)
            record.startRecording()
        } catch (e: Exception) {
            record.release()
            throw e
        }

        running.set(true)
        writer = Thread {
            Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO)
            val buffer = ByteArray(bufferSize)
            try {
                while (running.get()) {
                    val read = record.read(buffer, 0, buffer.size)
                    if (read > 0) {
                        sink.write(buffer, read)
                        dataBytes += read
                        trackPeak(buffer, read)
                    }
                }
            } catch (e: Exception) { // file I/O, or the encoder failing mid-take
                EventLog.error(tag = EventLog.AUDIO, message = "recording write error: ${e.message}")
            }
        }.also { it.start() }

        audioRecord = record
        this.sink = sink
        return sink.label
    }

    @SuppressLint("MissingPermission")
    private fun buildRecord(audioSource: Int, rate: Int): Pair<AudioRecord, Int>? {
        val minBuffer = AudioRecord.getMinBufferSize(rate, CHANNEL_CONFIG, ENCODING)
        if (minBuffer <= 0) return null
        val bufferSize = maxOf(minBuffer * 2, 8192)
        val record = try {
            AudioRecord.Builder()
                .setAudioSource(audioSource)
                .setAudioFormat(
                    AudioFormat.Builder()
                        .setSampleRate(rate)
                        .setChannelMask(CHANNEL_CONFIG)
                        .setEncoding(ENCODING)
                        .build()
                )
                .setBufferSizeInBytes(bufferSize)
                .build()
        } catch (e: Exception) {
            return null
        }
        if (record.state != AudioRecord.STATE_INITIALIZED) {
            record.release()
            return null
        }
        return record to bufferSize
    }

    /** Tracks the max absolute 16-bit little-endian sample value. */
    private fun trackPeak(buffer: ByteArray, length: Int) {
        var max = peak
        var i = 0
        while (i + 1 < length) {
            val sample = (buffer[i].toInt() and 0xFF) or (buffer[i + 1].toInt() shl 8)
            val abs = if (sample < 0) -sample else sample
            if (abs > max) max = abs
            i += 2
        }
        peak = max
    }

    fun stop(): Result? {
        running.set(false)
        writer?.join(3000)
        writer = null
        try {
            audioRecord?.stop()
        } catch (_: IllegalStateException) {
        }
        audioRecord?.release()
        audioRecord = null
        val out = sink ?: return null
        sink = null
        val take = out.close() ?: return null
        val voiced = (out as? SpeechGate)?.voiced ?: (peak > 0)
        return Result(take, dataBytes / (sampleRate * 2.0), peak, sampleRate, voiced)
    }
}
