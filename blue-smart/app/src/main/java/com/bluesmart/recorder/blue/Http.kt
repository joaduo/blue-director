package com.bluesmart.recorder.blue

import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

/** Blocking HTTP helpers; call them from Dispatchers.IO. */
internal object Http {

    data class Response(val code: Int, val body: String)

    private const val CONNECT_TIMEOUT_MS = 5_000

    /**
     * Base URL from what the user typed: "https://" is assumed without a
     * scheme, and a trailing slash is dropped. Blank stays blank.
     */
    fun normalizeBase(text: String): String {
        val trimmed = text.trim().trimEnd('/')
        if (trimmed.isEmpty()) return ""
        return if ("://" in trimmed) trimmed else "https://$trimmed"
    }

    @Throws(IOException::class)
    fun get(url: String, readTimeoutMs: Int = 5_000, auth: String? = null): Response =
        request(url, readTimeoutMs, auth) {}

    @Throws(IOException::class)
    fun post(
        url: String,
        body: ByteArray,
        contentType: String,
        readTimeoutMs: Int,
        auth: String? = null,
    ): Response =
        request(url, readTimeoutMs, auth) {
            requestMethod = "POST"
            doOutput = true
            setRequestProperty("Content-Type", contentType)
            setFixedLengthStreamingMode(body.size)
            outputStream.use { it.write(body) }
        }

    @Throws(IOException::class)
    fun delete(url: String, readTimeoutMs: Int = 5_000, auth: String? = null): Response =
        request(url, readTimeoutMs, auth) { requestMethod = "DELETE" }

    private fun request(
        url: String,
        readTimeoutMs: Int,
        auth: String?,
        send: HttpURLConnection.() -> Unit,
    ): Response {
        val connection = try {
            URL(url).openConnection() as HttpURLConnection
        } catch (e: Exception) { // malformed host
            throw IOException("bad url $url: ${e.message}", e)
        }
        try {
            connection.connectTimeout = CONNECT_TIMEOUT_MS
            connection.readTimeout = readTimeoutMs
            auth?.let {
                connection.setRequestProperty("Authorization", it)
            }
            connection.send()
            val code = connection.responseCode
            val stream = if (code < 400) connection.inputStream else connection.errorStream
            val body = stream?.use { it.readBytes().toString(Charsets.UTF_8) } ?: ""
            return Response(code, body)
        } catch (e: IOException) {
            throw e
        } catch (e: Exception) { // e.g. SecurityException, IllegalArgumentException from a bad host
            throw IOException(e.message ?: e.javaClass.simpleName, e)
        } finally {
            connection.disconnect()
        }
    }
}
