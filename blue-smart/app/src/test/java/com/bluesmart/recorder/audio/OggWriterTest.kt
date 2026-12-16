package com.bluesmart.recorder.audio

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder

class OggWriterTest {

    /** A 20 ms CELT fullband frame of silence: TOC 0xF8 (config 31, mono, one frame). */
    private val silence = byteArrayOf(0xF8.toByte(), 0xFF.toByte(), 0xFE.toByte())

    private class Page(val flags: Int, val granule: Long, val sequence: Int, val packets: List<ByteArray>)

    /** Independent bit-by-bit CRC, to cross-check the table-driven one. */
    private fun slowCrc(bytes: ByteArray): Int {
        var crc = 0
        for (b in bytes) {
            crc = crc xor ((b.toInt() and 0xFF) shl 24)
            repeat(8) { crc = if (crc < 0) (crc shl 1) xor 0x04C11DB7 else crc shl 1 }
        }
        return crc
    }

    private fun parse(stream: ByteArray): List<Page> {
        val pages = ArrayList<Page>()
        var pos = 0
        while (pos < stream.size) {
            assertEquals("OggS", String(stream, pos, 4, Charsets.US_ASCII))
            val header = ByteBuffer.wrap(stream, pos, 27).order(ByteOrder.LITTLE_ENDIAN)
            val flags = header.get(pos + 5).toInt()
            val granule = header.getLong(pos + 6)
            val sequence = header.getInt(pos + 18)
            val storedCrc = header.getInt(pos + 22)
            val segments = stream[pos + 26].toInt() and 0xFF
            val table = (0 until segments).map { stream[pos + 27 + it].toInt() and 0xFF }
            val size = 27 + segments + table.sum()

            val page = stream.copyOfRange(pos, pos + size)
            for (i in 22..25) page[i] = 0
            assertEquals("page $sequence CRC", slowCrc(page), storedCrc)

            val packets = ArrayList<ByteArray>()
            var bodyPos = pos + 27 + segments
            var packet = ByteArrayOutputStream()
            for (lace in table) {
                packet.write(stream, bodyPos, lace)
                bodyPos += lace
                if (lace < 255) {
                    packets += packet.toByteArray()
                    packet = ByteArrayOutputStream()
                }
            }
            assertEquals("page $sequence ends on a packet boundary", 0, packet.size())
            pages += Page(flags, granule, sequence, packets)
            pos += size
        }
        return pages
    }

    @Test
    fun crcMatchesBitwiseReference() {
        val data = ByteArray(1000) { (it * 31 + 7).toByte() }
        assertEquals(slowCrc(data), OggWriter.crc(data))
        assertEquals(0, OggWriter.crc(ByteArray(0)))
    }

    @Test
    fun packetDurationComesFromTheTocByte() {
        assertEquals(960, OggWriter.opusPacketSamples(silence))                       // CELT 20 ms
        assertEquals(960, OggWriter.opusPacketSamples(byteArrayOf(0x08)))             // SILK NB 20 ms
        assertEquals(480, OggWriter.opusPacketSamples(byteArrayOf(0x60)))             // hybrid 10 ms
        assertEquals(1920, OggWriter.opusPacketSamples(byteArrayOf(0x09, 0, 0)))      // two 20 ms frames
        assertEquals(2880, OggWriter.opusPacketSamples(byteArrayOf(0x0B, 0x03)))      // three 20 ms frames
        assertEquals(0, OggWriter.opusPacketSamples(ByteArray(0)))
    }

    @Test
    fun streamHasHeadersPagesAndEndFlag() {
        val out = ByteArrayOutputStream()
        val writer = OggWriter(out, serial = 0x1234, maxPacketsPerPage = 50)
        val head = OggWriter.opusHead(1, 312, 16000)
        val tags = OggWriter.opusTags("test")
        writer.writeHeaders(head, tags)
        repeat(120) { writer.writePacket(silence, 960) }
        writer.finish()

        val pages = parse(out.toByteArray())
        assertEquals(listOf(0, 1, 2, 3, 4), pages.map { it.sequence })
        assertEquals(0x02, pages[0].flags)                     // beginning of stream
        assertArrayEquals(head, pages[0].packets.single())
        assertArrayEquals(tags, pages[1].packets.single())
        assertEquals(listOf(50, 50, 20), pages.drop(2).map { it.packets.size })
        assertEquals(listOf(48_000L, 96_000L, 115_200L), pages.drop(2).map { it.granule })
        assertEquals(0x04, pages.last().flags)                 // end of stream
        assertTrue(pages.drop(2).flatMap { it.packets }.all { it.contentEquals(silence) })
    }

    @Test
    fun lacingHandlesLargeAndExactMultipleSizes() {
        val out = ByteArrayOutputStream()
        val writer = OggWriter(out, serial = 1)
        writer.writeHeaders(OggWriter.opusHead(1, 312, 16000), OggWriter.opusTags("test"))
        val sizes = listOf(1, 254, 255, 256, 510, 1275)
        val packets = sizes.map { size -> ByteArray(size) { (it + size).toByte() }.also { it[0] = 0xF8.toByte() } }
        packets.forEach { writer.writePacket(it, 960) }
        writer.finish()

        val audio = parse(out.toByteArray()).drop(2).flatMap { it.packets }
        assertEquals(sizes, audio.map { it.size })
        packets.zip(audio).forEach { (expected, actual) -> assertArrayEquals(expected, actual) }
    }

    @Test
    fun emptyTakeStillEndsTheStream() {
        val out = ByteArrayOutputStream()
        val writer = OggWriter(out, serial = 1)
        writer.writeHeaders(OggWriter.opusHead(1, 312, 16000), OggWriter.opusTags("test"))
        writer.finish()
        val pages = parse(out.toByteArray())
        assertEquals(3, pages.size)
        assertEquals(0x04, pages.last().flags)
        assertTrue(pages.last().packets.isEmpty())
    }

    /** Writes a 3 s file that ffprobe / ffmpeg can check outside the test run. */
    @Test
    fun writesSampleFileForExternalDecoders() {
        val file = File("build/test-output/silence.ogg").apply { parentFile?.mkdirs() }
        file.outputStream().use { out ->
            val writer = OggWriter(out, serial = 42)
            writer.writeHeaders(OggWriter.opusHead(1, 312, 16000), OggWriter.opusTags("blue-smart test"))
            repeat(150) { writer.writePacket(silence, 960) }
            writer.finish()
        }
        assertTrue(file.length() > 0)
    }
}
