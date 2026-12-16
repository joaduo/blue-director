package com.bluesmart.recorder.audio

import android.content.Context
import com.bluesmart.recorder.recordings.Recordings
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileOutputStream
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/** A finished take: a WAV file on disk, or an encoded blob kept in memory. */
sealed interface Take {
    data class WavFileTake(val file: File) : Take

    class BlobTake(val bytes: ByteArray, val mime: String) : Take
}

/**
 * Where [VoiceRecorder] puts the PCM it captures (16-bit little-endian mono).
 * [open] runs on the caller's thread, [write] on the capture thread, and
 * [close] after the capture thread has ended.
 */
interface TakeSink {
    /** Short name of the take for the UI and the log. */
    val label: String

    fun open(sampleRate: Int)

    fun write(pcm: ByteArray, length: Int)

    /** Finishes the take. Returns null when nothing usable was produced. */
    fun close(): Take?
}

/** Writes a WAV file in the recordings folder (the Recorder screen's takes). */
class WavFileSink(context: Context) : TakeSink {

    private val file = File(
        Recordings.dir(context),
        "rec_" + SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date()) + ".wav"
    )
    private var stream: FileOutputStream? = null
    private var sampleRate = 0
    private var dataBytes = 0

    override val label: String get() = file.name

    override fun open(sampleRate: Int) {
        this.sampleRate = sampleRate
        stream = FileOutputStream(file).also {
            it.write(WavFile.header(sampleRate, 0)) // placeholder, patched with real sizes on close
        }
    }

    override fun write(pcm: ByteArray, length: Int) {
        stream?.write(pcm, 0, length)
        dataBytes += length
    }

    override fun close(): Take? {
        val out = stream ?: return null
        stream = null
        out.close()
        WavFile.patchHeader(file, sampleRate, dataBytes)
        return Take.WavFileTake(file)
    }
}

/**
 * Swallows every frame and produces nothing — the threshold-calibration
 * pseudo-take: the capture runs only so the gate can measure levels.
 */
class DiscardSink : TakeSink {

    override val label = "meter"

    override fun open(sampleRate: Int) {}

    override fun write(pcm: ByteArray, length: Int) {}

    override fun close(): Take? = null
}

/** Builds a WAV in memory: the fallback when no Opus encoder is available. */
class WavMemorySink : TakeSink {

    private val data = ByteArrayOutputStream()
    private var sampleRate = 0

    override val label = "wav"

    override fun open(sampleRate: Int) {
        this.sampleRate = sampleRate
    }

    override fun write(pcm: ByteArray, length: Int) = data.write(pcm, 0, length)

    override fun close(): Take? {
        if (sampleRate == 0) return null
        return Take.BlobTake(WavFile.header(sampleRate, data.size()) + data.toByteArray(), "audio/wav")
    }
}
