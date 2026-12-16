package com.bluesmart.recorder.audio

import java.io.File
import java.io.IOException
import java.io.RandomAccessFile
import java.nio.ByteBuffer
import java.nio.ByteOrder

/** Minimal RIFF/WAVE helpers for 16-bit PCM. */
object WavFile {

    const val HEADER_SIZE = 44

    /** Standard 44-byte header for mono 16-bit PCM. */
    fun header(sampleRate: Int, dataSize: Int): ByteArray {
        val header = ByteBuffer.allocate(HEADER_SIZE).order(ByteOrder.LITTLE_ENDIAN)
        header.put("RIFF".toByteArray(Charsets.US_ASCII))
        header.putInt(36 + dataSize)
        header.put("WAVE".toByteArray(Charsets.US_ASCII))
        header.put("fmt ".toByteArray(Charsets.US_ASCII))
        header.putInt(16)                    // PCM chunk size
        header.putShort(1)                   // PCM format
        header.putShort(1)                   // mono
        header.putInt(sampleRate)
        header.putInt(sampleRate * 2)        // byte rate: mono * 16-bit
        header.putShort(2)                   // block align
        header.putShort(16)                  // bits per sample
        header.put("data".toByteArray(Charsets.US_ASCII))
        header.putInt(dataSize)
        return header.array()
    }

    /** Rewrites the header of [file] once the final data size is known. */
    fun patchHeader(file: File, sampleRate: Int, dataSize: Int) {
        RandomAccessFile(file, "rw").use { raf ->
            raf.seek(0)
            raf.write(header(sampleRate, dataSize))
        }
    }

    data class Info(
        val sampleRate: Int,
        val channels: Int,
        val bitsPerSample: Int,
        val dataOffset: Long,
        val dataSize: Long,
    ) {
        val durationMs: Long
            get() = dataSize * 1000 / (sampleRate.toLong() * channels * (bitsPerSample / 8)).coerceAtLeast(1)
    }

    /** Parses the chunks of a WAV file (any chunk order, extra chunks skipped). */
    fun readInfo(file: File): Info {
        RandomAccessFile(file, "r").use { raf ->
            val riff = ByteArray(12)
            raf.readFully(riff)
            if (String(riff, 0, 4, Charsets.US_ASCII) != "RIFF" ||
                String(riff, 8, 4, Charsets.US_ASCII) != "WAVE"
            ) throw IOException("not a WAV file: ${file.name}")
            var format: Info? = null
            val chunkHeader = ByteArray(8)
            while (raf.filePointer + 8 <= raf.length()) {
                raf.readFully(chunkHeader)
                val id = String(chunkHeader, 0, 4, Charsets.US_ASCII)
                val size = ByteBuffer.wrap(chunkHeader, 4, 4).order(ByteOrder.LITTLE_ENDIAN).int.toLong() and 0xFFFFFFFFL
                when (id) {
                    "fmt " -> {
                        val fmt = ByteArray(size.toInt())
                        raf.readFully(fmt)
                        val b = ByteBuffer.wrap(fmt).order(ByteOrder.LITTLE_ENDIAN)
                        val audioFormat = b.getShort(0).toInt()
                        if (audioFormat != 1 && audioFormat != -2 /* EXTENSIBLE */) {
                            throw IOException("unsupported WAV encoding $audioFormat (need PCM)")
                        }
                        format = Info(
                            sampleRate = b.getInt(4),
                            channels = b.getShort(2).toInt(),
                            bitsPerSample = b.getShort(14).toInt(),
                            dataOffset = 0, dataSize = 0,
                        )
                    }
                    "data" -> {
                        val f = format ?: throw IOException("WAV data before fmt chunk")
                        if (f.bitsPerSample != 16) throw IOException("unsupported WAV: ${f.bitsPerSample}-bit (need 16)")
                        // Takes still being written have size 0 in the header: use the file length.
                        val available = raf.length() - raf.filePointer
                        val dataSize = if (size == 0L || size > available) available else size
                        return f.copy(dataOffset = raf.filePointer, dataSize = dataSize)
                    }
                    else -> raf.seek(raf.filePointer + size + (size and 1))
                }
            }
            throw IOException("WAV has no data chunk: ${file.name}")
        }
    }
}
