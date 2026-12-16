package com.bluesmart.recorder.stt

import android.annotation.SuppressLint
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.ParcelFileDescriptor
import android.os.Process
import android.os.SystemClock
import com.bluesmart.recorder.audio.WavFile
import com.bluesmart.recorder.log.EventLog
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.io.OutputStream
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.log10
import kotlin.math.sqrt

/** All engines receive 16 kHz mono 16-bit little-endian PCM. */
const val ENGINE_SAMPLE_RATE = 16_000

/** A pipe whose read end goes to an engine; the write end is fed by [PipeWriter]. */
class PcmPipe {
    private val fds = ParcelFileDescriptor.createPipe()
    val readEnd: ParcelFileDescriptor = fds[0]
    val writeEnd: ParcelFileDescriptor = fds[1]
}

/**
 * Writes PCM chunks to a pipe from its own thread, so a slow or finished
 * reader never blocks audio capture. [close] sends EOF.
 */
class PipeWriter(pipe: PcmPipe) {
    private val out: OutputStream = ParcelFileDescriptor.AutoCloseOutputStream(pipe.writeEnd)
    private val queue = LinkedBlockingQueue<ByteArray>()
    private val end = ByteArray(0)
    @Volatile private var broken = false

    private val thread = Thread {
        try {
            while (true) {
                val chunk = queue.take()
                if (chunk === end) break
                if (!broken) {
                    try {
                        out.write(chunk)
                    } catch (e: IOException) {
                        broken = true // reader closed (engine finished): drop the rest
                    }
                }
            }
        } finally {
            try { out.close() } catch (_: IOException) {}
        }
    }.apply { name = "stt-pipe-writer"; start() }

    fun write(chunk: ByteArray) {
        if (!broken) queue.put(chunk)
    }

    fun close() {
        queue.put(end)
        thread.join(2_000)
    }
}

/**
 * Live capture for STT: records 16 kHz mono from [device] (null = default)
 * into [wav] and forwards the same PCM to [pipe] (null when the engine uses
 * the mic itself, never the case today). Bluetooth call links may only give
 * 8 kHz: that is upsampled ×2 so engines always get 16 kHz.
 */
class PcmCapture(
    private val wav: File,
    private val pipe: PcmPipe?,
    private val onLevel: (Float) -> Unit,
) {
    private var record: AudioRecord? = null
    private var thread: Thread? = null
    private var writer: PipeWriter? = null
    private val running = AtomicBoolean(false)
    @Volatile private var dataBytes = 0
    var startedAt = 0L
        private set
    var captureRate = ENGINE_SAMPLE_RATE
        private set

    @SuppressLint("MissingPermission")
    fun start(device: AudioDeviceInfo?, bluetooth: Boolean) {
        val source = if (bluetooth) MediaRecorder.AudioSource.VOICE_COMMUNICATION else MediaRecorder.AudioSource.MIC
        val rates = if (bluetooth) intArrayOf(16_000, 8_000) else intArrayOf(16_000)
        val (rec, bufferSize) = rates.asSequence().mapNotNull { build(source, it) }.firstOrNull()
            ?: error("AudioRecord failed to initialize for STT (source $source)")
        captureRate = rec.sampleRate
        if (device != null && !rec.setPreferredDevice(device)) {
            EventLog.error("stt: setPreferredDevice rejected — using default input")
        }
        val wavOut = FileOutputStream(wav)
        wavOut.write(WavFile.header(ENGINE_SAMPLE_RATE, 0))
        writer = pipe?.let { PipeWriter(it) }
        rec.startRecording()
        startedAt = SystemClock.elapsedRealtime()
        running.set(true)
        record = rec
        thread = Thread {
            Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO)
            val buffer = ByteArray(bufferSize)
            try {
                while (running.get()) {
                    val read = rec.read(buffer, 0, buffer.size)
                    if (read <= 0) continue
                    val pcm = if (captureRate == 8_000) upsample2x(buffer, read) else buffer.copyOf(read)
                    wavOut.write(pcm)
                    dataBytes += pcm.size
                    writer?.write(pcm)
                    onLevel(levelDb(pcm))
                }
            } catch (e: IOException) {
                EventLog.error("stt: capture write error: ${e.message}")
            } finally {
                try { wavOut.close() } catch (_: IOException) {}
            }
        }.apply { name = "stt-capture"; start() }
    }

    /** Stops capture, sends EOF to the engine, finalizes the WAV. Returns the audio duration in ms. */
    fun stop(): Long {
        if (!running.getAndSet(false)) return durationMs()
        thread?.join(3_000)
        thread = null
        try { record?.stop() } catch (_: IllegalStateException) {}
        record?.release()
        record = null
        writer?.close()
        writer = null
        WavFile.patchHeader(wav, ENGINE_SAMPLE_RATE, dataBytes)
        return durationMs()
    }

    private fun durationMs() = dataBytes / 2L * 1000 / ENGINE_SAMPLE_RATE

    @SuppressLint("MissingPermission")
    private fun build(source: Int, rate: Int): Pair<AudioRecord, Int>? {
        val min = AudioRecord.getMinBufferSize(rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        if (min <= 0) return null
        // ~100 ms reads keep partial results snappy.
        val bufferSize = maxOf(min, rate / 10 * 2)
        val rec = try {
            AudioRecord.Builder()
                .setAudioSource(source)
                .setAudioFormat(
                    AudioFormat.Builder()
                        .setSampleRate(rate)
                        .setChannelMask(AudioFormat.CHANNEL_IN_MONO)
                        .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                        .build()
                )
                .setBufferSizeInBytes(bufferSize * 2)
                .build()
        } catch (e: Exception) {
            return null
        }
        if (rec.state != AudioRecord.STATE_INITIALIZED) {
            rec.release()
            return null
        }
        return rec to bufferSize
    }
}

/**
 * Feeds a WAV file to [pipe] as 16 kHz mono PCM (downmixed / resampled as
 * needed) at real-time pace or as fast as the reader takes it.
 */
class WavFeeder(private val wav: File, private val pipe: PcmPipe, private val realtime: Boolean) {

    private val cancelled = AtomicBoolean(false)
    private var thread: Thread? = null

    /** Duration of the audio in ms (known before feeding starts). */
    val durationMs: Long
    private val pcm: ByteArray

    init {
        val info = WavFile.readInfo(wav)
        pcm = toEngineFormat(wav, info)
        durationMs = pcm.size / 2L * 1000 / ENGINE_SAMPLE_RATE
    }

    /** Starts feeding; [onEnd] runs on the feeder thread after EOF is sent. */
    fun start(onEnd: () -> Unit) {
        val writer = PipeWriter(pipe)
        thread = Thread {
            val chunkBytes = ENGINE_SAMPLE_RATE / 10 * 2 // 100 ms
            val t0 = SystemClock.elapsedRealtime()
            var offset = 0
            while (offset < pcm.size && !cancelled.get()) {
                val end = minOf(offset + chunkBytes, pcm.size)
                writer.write(pcm.copyOfRange(offset, end))
                offset = end
                if (realtime) {
                    val due = t0 + offset / 2L * 1000 / ENGINE_SAMPLE_RATE
                    val wait = due - SystemClock.elapsedRealtime()
                    if (wait > 0) Thread.sleep(wait)
                }
            }
            writer.close()
            onEnd()
        }.apply { name = "stt-feeder"; start() }
    }

    fun cancel() {
        cancelled.set(true)
    }

    private companion object {
        fun toEngineFormat(file: File, info: WavFile.Info): ByteArray {
            val raw = ByteArray(info.dataSize.toInt())
            java.io.RandomAccessFile(file, "r").use { it.seek(info.dataOffset); it.readFully(raw) }
            val frames = raw.size / (2 * info.channels)
            // Downmix to mono.
            val mono = ShortArray(frames)
            for (f in 0 until frames) {
                var sum = 0
                for (c in 0 until info.channels) {
                    val i = (f * info.channels + c) * 2
                    sum += (raw[i].toInt() and 0xFF) or (raw[i + 1].toInt() shl 8)
                }
                mono[f] = (sum / info.channels).toShort()
            }
            // Linear resample to 16 kHz.
            val out = if (info.sampleRate == ENGINE_SAMPLE_RATE) mono else {
                val n = (frames.toLong() * ENGINE_SAMPLE_RATE / info.sampleRate).toInt()
                val step = info.sampleRate.toDouble() / ENGINE_SAMPLE_RATE
                ShortArray(n) { k ->
                    val pos = k * step
                    val i = pos.toInt()
                    val a = mono[minOf(i, frames - 1)]
                    val b = mono[minOf(i + 1, frames - 1)]
                    (a + (b - a) * (pos - i)).toInt().toShort()
                }
            }
            val bytes = ByteArray(out.size * 2)
            out.forEachIndexed { i, s ->
                bytes[2 * i] = (s.toInt() and 0xFF).toByte()
                bytes[2 * i + 1] = (s.toInt() shr 8).toByte()
            }
            return bytes
        }
    }
}

/** 8 kHz → 16 kHz by linear interpolation (16-bit LE mono). */
private fun upsample2x(buffer: ByteArray, length: Int): ByteArray {
    val samples = length / 2
    val out = ByteArray(samples * 4)
    var prev = if (samples > 0) sampleAt(buffer, 0) else 0
    for (i in 0 until samples) {
        val cur = sampleAt(buffer, i)
        val mid = (prev + cur) / 2
        putSample(out, 2 * i, mid)
        putSample(out, 2 * i + 1, cur)
        prev = cur
    }
    return out
}

private fun sampleAt(b: ByteArray, i: Int) = (b[2 * i].toInt() and 0xFF) or (b[2 * i + 1].toInt() shl 8)

private fun putSample(b: ByteArray, i: Int, v: Int) {
    b[2 * i] = (v and 0xFF).toByte()
    b[2 * i + 1] = (v shr 8).toByte()
}

/** RMS level in dBFS (−90…0). */
private fun levelDb(pcm: ByteArray): Float {
    val n = pcm.size / 2
    if (n == 0) return -90f
    var sum = 0.0
    for (i in 0 until n) {
        val s = sampleAt(pcm, i).toDouble()
        sum += s * s
    }
    val rms = sqrt(sum / n) / 32768.0
    return if (rms <= 0) -90f else (20 * log10(rms)).toFloat().coerceAtLeast(-90f)
}
