package com.bluesmart.recorder.audio

import java.io.ByteArrayOutputStream
import java.io.OutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * Minimal Ogg muxer for one Opus stream (RFC 3533 pages, RFC 7845 mapping).
 * MediaMuxer only writes to files, and takes are kept in memory.
 *
 * Call [writeHeaders] once, [writePacket] for each Opus packet, then [finish].
 * A page only holds whole packets, so a packet never spans two pages.
 */
class OggWriter(
    private val out: OutputStream,
    private val serial: Int,
    private val maxPacketsPerPage: Int = 50, // one second of 20 ms frames
) {
    private var pageSequence = 0
    /** Samples at 48 kHz up to the end of the last packet given to [writePacket]. */
    private var granule = 0L
    private val pending = ArrayList<ByteArray>()
    private var pendingSegments = 0

    fun writeHeaders(opusHead: ByteArray, opusTags: ByteArray) {
        writePage(listOf(opusHead), 0, FLAG_BOS)
        writePage(listOf(opusTags), 0, 0)
    }

    /** [samples48k] is the packet's duration in 48 kHz samples (see [opusPacketSamples]). */
    fun writePacket(packet: ByteArray, samples48k: Int) {
        val segments = packet.size / 255 + 1
        require(segments <= 255) { "Opus packet too large for one Ogg page: ${packet.size} bytes" }
        // Flush before adding, so the last packets are still pending when finish() sets EOS.
        if (pending.size >= maxPacketsPerPage || pendingSegments + segments > 255) flush(0)
        pending += packet
        pendingSegments += segments
        granule += samples48k
    }

    /** Writes the last page with the end-of-stream flag. */
    fun finish() = flush(FLAG_EOS)

    private fun flush(flags: Int) {
        writePage(pending, granule, flags)
        pending.clear()
        pendingSegments = 0
    }

    private fun writePage(packets: List<ByteArray>, granulePosition: Long, flags: Int) {
        val lacing = ByteArrayOutputStream()
        for (packet in packets) {
            var left = packet.size
            while (left >= 255) {
                lacing.write(255)
                left -= 255
            }
            lacing.write(left) // a value below 255 ends the packet (0 when the size is a multiple of 255)
        }
        val table = lacing.toByteArray()
        val bodySize = packets.sumOf { it.size }
        val page = ByteBuffer.allocate(HEADER_SIZE + table.size + bodySize).order(ByteOrder.LITTLE_ENDIAN)
        page.put(CAPTURE_PATTERN)
        page.put(0)                      // stream structure version
        page.put(flags.toByte())
        page.putLong(granulePosition)
        page.putInt(serial)
        page.putInt(pageSequence++)
        page.putInt(0)                   // CRC, filled in below
        page.put(table.size.toByte())
        page.put(table)
        packets.forEach(page::put)
        val bytes = page.array()
        page.putInt(CRC_OFFSET, crc(bytes))
        out.write(bytes)
    }

    companion object {
        private const val FLAG_BOS = 0x02
        private const val FLAG_EOS = 0x04
        private const val HEADER_SIZE = 27
        private const val CRC_OFFSET = 22
        private val CAPTURE_PATTERN = "OggS".toByteArray(Charsets.US_ASCII)

        /** Pre-skip libopus reports at 48 kHz (6.5 ms), used when the encoder gives no header. */
        const val DEFAULT_PRE_SKIP = 312

        /** Ogg CRC-32: polynomial 0x04C11DB7, no reflection, initial value and final XOR of 0. */
        private val CRC_TABLE = IntArray(256) { index ->
            var r = index shl 24
            repeat(8) { r = if (r and 0x80000000.toInt() != 0) (r shl 1) xor 0x04C11DB7 else r shl 1 }
            r
        }

        fun crc(bytes: ByteArray): Int {
            var crc = 0
            for (b in bytes) {
                crc = (crc shl 8) xor CRC_TABLE[((crc ushr 24) xor (b.toInt() and 0xFF)) and 0xFF]
            }
            return crc
        }

        /** Identification header for mono or stereo (channel mapping family 0). */
        fun opusHead(channels: Int, preSkip: Int, inputSampleRate: Int): ByteArray =
            ByteBuffer.allocate(19).order(ByteOrder.LITTLE_ENDIAN)
                .put("OpusHead".toByteArray(Charsets.US_ASCII))
                .put(1)                          // version
                .put(channels.toByte())
                .putShort(preSkip.toShort())
                .putInt(inputSampleRate)
                .putShort(0)                     // output gain
                .put(0)                          // mapping family
                .array()

        /** Comment header with a vendor string and no user comments. */
        fun opusTags(vendor: String): ByteArray {
            val v = vendor.toByteArray(Charsets.UTF_8)
            return ByteBuffer.allocate(8 + 4 + v.size + 4).order(ByteOrder.LITTLE_ENDIAN)
                .put("OpusTags".toByteArray(Charsets.US_ASCII))
                .putInt(v.size)
                .put(v)
                .putInt(0)
                .array()
        }

        /** Duration of an Opus packet in 48 kHz samples, read from its TOC byte (RFC 6716 §3.1). */
        fun opusPacketSamples(packet: ByteArray): Int {
            if (packet.isEmpty()) return 0
            val toc = packet[0].toInt() and 0xFF
            val config = toc shr 3
            val frameSamples = when {
                config < 12 -> intArrayOf(480, 960, 1920, 2880)[config % 4]   // SILK: 10/20/40/60 ms
                config < 16 -> intArrayOf(480, 960)[config % 2]                // hybrid: 10/20 ms
                else -> intArrayOf(120, 240, 480, 960)[config % 4]             // CELT: 2.5/5/10/20 ms
            }
            val frames = when (toc and 0x03) {
                0 -> 1
                1, 2 -> 2
                else -> if (packet.size > 1) packet[1].toInt() and 0x3F else 0
            }
            return frameSamples * frames
        }
    }
}
