package com.bluesmart.recorder.audio

import android.media.MediaCodec
import android.media.MediaFormat
import androidx.annotation.RequiresApi
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import kotlin.random.Random

/**
 * Encodes the take to Opus with the platform encoder (API 29+) and wraps the
 * packets in Ogg, all in memory. Sample rate must be one Opus accepts
 * (8, 12, 16, 24 or 48 kHz).
 */
@RequiresApi(29)
class OpusOggSink(private val bitrate: Int) : TakeSink {

    override val label = "opus ${bitrate / 1000} kbps"

    private val out = ByteArrayOutputStream()
    private val info = MediaCodec.BufferInfo()
    private var codec: MediaCodec? = null
    private var writer: OggWriter? = null
    private var encoderHead: ByteArray? = null
    private var sampleRate = 16000
    private var samplesQueued = 0L

    override fun open(sampleRate: Int) {
        this.sampleRate = sampleRate
        val format = MediaFormat.createAudioFormat(MediaFormat.MIMETYPE_AUDIO_OPUS, sampleRate, 1).apply {
            setInteger(MediaFormat.KEY_BIT_RATE, bitrate)
            setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 16 * 1024)
        }
        val created = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_AUDIO_OPUS)
        try {
            created.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
            created.start()
        } catch (e: Exception) {
            created.release()
            throw e
        }
        codec = created
    }

    override fun write(pcm: ByteArray, length: Int) {
        val encoder = codec ?: return
        val usable = length and 1.inv() // whole 16-bit samples only
        var offset = 0
        while (offset < usable) {
            val index = encoder.dequeueInputBuffer(TIMEOUT_US)
            if (index >= 0) {
                val buffer = encoder.getInputBuffer(index)!!
                buffer.clear()
                val count = minOf(buffer.remaining() and 1.inv(), usable - offset)
                buffer.put(pcm, offset, count)
                encoder.queueInputBuffer(index, 0, count, presentationTimeUs(), 0)
                offset += count
                samplesQueued += count / 2
            }
            drain(encoder, untilEnd = false)
        }
    }

    override fun close(): Take? {
        val encoder = codec ?: return null
        codec = null
        try {
            var queued = false
            repeat(MAX_END_TRIES) {
                if (queued) return@repeat
                val index = encoder.dequeueInputBuffer(TIMEOUT_US)
                if (index >= 0) {
                    encoder.queueInputBuffer(
                        index, 0, 0, presentationTimeUs(), MediaCodec.BUFFER_FLAG_END_OF_STREAM
                    )
                    queued = true
                } else {
                    drain(encoder, untilEnd = false)
                }
            }
            if (queued) drain(encoder, untilEnd = true)
            oggWriter().finish()
        } finally {
            try {
                encoder.stop()
            } catch (_: IllegalStateException) {
            }
            encoder.release()
        }
        return Take.BlobTake(out.toByteArray(), "audio/ogg")
    }

    private fun presentationTimeUs() = samplesQueued * 1_000_000L / sampleRate

    private fun drain(encoder: MediaCodec, untilEnd: Boolean) {
        var idleTries = 0
        while (true) {
            val index = encoder.dequeueOutputBuffer(info, if (untilEnd) TIMEOUT_US else 0)
            when {
                index == MediaCodec.INFO_TRY_AGAIN_LATER -> {
                    if (!untilEnd || ++idleTries > MAX_END_TRIES) return
                }
                index == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED ->
                    encoder.outputFormat.getByteBuffer("csd-0")?.let { csd ->
                        encoderHead = extractOpusHead(csd.toBytes()) ?: encoderHead
                    }
                index >= 0 -> {
                    idleTries = 0
                    val bytes = ByteArray(info.size)
                    encoder.getOutputBuffer(index)?.let { buffer ->
                        buffer.position(info.offset)
                        buffer.get(bytes)
                    }
                    if (info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG != 0) {
                        encoderHead = extractOpusHead(bytes) ?: encoderHead
                    } else if (bytes.isNotEmpty()) {
                        oggWriter().writePacket(bytes, OggWriter.opusPacketSamples(bytes))
                    }
                    val ended = info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0
                    encoder.releaseOutputBuffer(index, false)
                    if (ended) return
                }
            }
        }
    }

    /** Created on the first packet, once the encoder's header (with its pre-skip) is known. */
    private fun oggWriter(): OggWriter = writer ?: OggWriter(out, Random.nextInt()).also {
        val head = encoderHead ?: OggWriter.opusHead(1, OggWriter.DEFAULT_PRE_SKIP, sampleRate)
        it.writeHeaders(head, OggWriter.opusTags("blue-smart"))
        writer = it
    }

    private fun ByteBuffer.toBytes(): ByteArray = duplicate().let { copy ->
        ByteArray(copy.remaining()).also(copy::get)
    }

    companion object {
        private const val TIMEOUT_US = 10_000L
        private const val MAX_END_TRIES = 300 // 3 s at TIMEOUT_US

        private val OPUS_HEAD_MAGIC = "OpusHead".toByteArray(Charsets.US_ASCII)

        /**
         * Finds the 19-byte identification header inside the encoder's codec
         * config. Android wraps it in its own "AOPUSHDR" framing on some
         * versions, so the magic is searched for instead of assumed at 0.
         * Returns null for anything but channel mapping family 0.
         */
        fun extractOpusHead(config: ByteArray): ByteArray? {
            val start = (0..config.size - 19).firstOrNull { i ->
                OPUS_HEAD_MAGIC.indices.all { config[i + it] == OPUS_HEAD_MAGIC[it] }
            } ?: return null
            if (config[start + 18].toInt() != 0) return null
            return config.copyOfRange(start, start + 19)
        }
    }
}
