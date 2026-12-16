package com.bluesmart.recorder.blue

import android.content.Context
import android.os.SystemClock
import com.bluesmart.recorder.audio.Take
import com.bluesmart.recorder.log.EventLog
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.IOException

/** Which services answered their health check; null = not checked. */
data class ServerCheck(
    val voice: Boolean? = null,
    val agent: Boolean? = null,
    /** The protected `/auth/check` probe accepted the credentials;
     * null when no server answered (404 on older servers = unknown). */
    val auth: Boolean? = null,
    val error: UploadOutcome? = null,
)

/** Answer of a `/transcribe` upload without forwarding: the transcript, or why it failed. */
data class TranscribeResult(
    /** Recognized text (may be blank); null = the request failed, see [outcome]. */
    val transcript: String? = null,
    val outcome: UploadOutcome = UploadOutcome.SENT,
    /** Server VAD verdict: speech / silence / null when the gate did not run. */
    val serverSpeech: Boolean? = null,
    val detail: String? = null,
)

/**
 * Sends takes to the director, reached under /agent of the configured
 * server URL (see [BluePrefs.baseUrl]). The voice server is an optional
 * satellite — takes used to post to its /voice/transcribe, which still
 * answers as a compat delegate for older clients.
 */
class BlueUploader(context: Context) {

    private val prefs = BluePrefs(context)

    /** Health of the secretary behind the configured URL; the voice
     * satellite is probed opportunistically (absent is not an error). */
    suspend fun check(): ServerCheck = withContext(Dispatchers.IO) {
        val base = prefs.baseUrl
        if (base.isEmpty()) return@withContext ServerCheck(error = UploadOutcome.NOT_CONFIGURED)
        val agent = try {
            healthy("$base/agent/health")
        } catch (e: IOException) {
            EventLog.error(tag = EventLog.AUDIO, message = "blue: ${e.message}")
            return@withContext ServerCheck(error = UploadOutcome.NO_CONNECTION)
        }
        val voice = try {
            healthy("$base/voice/health")
        } catch (e: IOException) {
            false
        }
        // AuthGate probes: /health is public, /auth/check demands
        // credentials — a 401 there means the stored pair is wrong.
        val probes = listOfNotNull(
            if (agent) "$base/agent/auth/check" else null,
            if (voice) "$base/voice/auth/check" else null,
        ).mapNotNull { url ->
            try {
                Http.get(url, auth = prefs.authHeader()).code == 200
            } catch (e: IOException) {
                null // unreachable here says nothing about auth
            }
        }
        ServerCheck(
            voice = voice,
            agent = agent,
            auth = if (probes.isEmpty()) null else probes.all { it },
        )
    }

    /** URL of the web client for the configured env, or null when no server is set. */
    fun webClientUrl(): String? = prefs.baseUrl.ifEmpty { null }

    @Throws(IOException::class)
    private fun healthy(url: String) =
        Http.get(url, auth = prefs.authHeader()).code == 200

    /**
     * Sends [take] on behalf of this phone's bus identity ([BluePrefs.clientId]):
     * the turn is the phone's, so the server assigns its reply to the phone.
     * [origin] (who started the take) is passed on for the server log;
     * [conversation] pins the prompt to the conversation the take was
     * dictated in — a turn running there queues it instead of the prompt
     * landing wherever the server has moved since.
     */
    suspend fun upload(
        take: Take.BlobTake,
        origin: String? = null,
        conversation: String? = null,
    ): UploadResult = withContext(Dispatchers.IO) {
        val base = prefs.baseUrl
        if (base.isEmpty()) return@withContext result(UploadOutcome.NOT_CONFIGURED)
        try {
            post(take, base, origin, conversation)
        } catch (e: IOException) {
            result(UploadOutcome.NO_CONNECTION, detail = e.message)
        }
    }

    /**
     * Transcribes [take] without dispatching it — the hands-free path, which
     * needs the text first (stop-word check) and then submits the prompt over
     * the bus itself. `/transcribe` without `forward` answers 200 + the
     * transcript; Whisper runs inline so the read can take a few seconds.
     */
    suspend fun transcribe(take: Take.BlobTake): TranscribeResult = withContext(Dispatchers.IO) {
        val base = prefs.baseUrl
        if (base.isEmpty()) return@withContext TranscribeResult(outcome = UploadOutcome.NOT_CONFIGURED)
        try {
            val response = Http.post(
                "$base/agent/transcribe", take.bytes, take.mime,
                TRANSCRIBE_READ_TIMEOUT_MS, auth = prefs.authHeader(),
            )
            when (response.code) {
                200 -> {
                    val json = try {
                        JSONObject(response.body)
                    } catch (e: Exception) {
                        JSONObject()
                    }
                    TranscribeResult(
                        transcript = json.optString("transcript"),
                        serverSpeech = speechDetected(json),
                    )
                }
                404, 502 -> TranscribeResult(outcome = UploadOutcome.SERVER_NOT_FOUND, detail = "HTTP ${response.code}")
                422 -> TranscribeResult(outcome = UploadOutcome.AUDIO_REJECTED, detail = response.body)
                503 -> TranscribeResult(outcome = UploadOutcome.STT_OFF, detail = response.body)
                else -> TranscribeResult(outcome = UploadOutcome.SERVER_ERROR, detail = "HTTP ${response.code} ${response.body}")
            }
        } catch (e: IOException) {
            TranscribeResult(outcome = UploadOutcome.NO_CONNECTION, detail = e.message)
        }
    }

    @Throws(IOException::class)
    private fun post(take: Take.BlobTake, base: String, origin: String?, conversation: String?): UploadResult {
        val url = "$base/agent/transcribe?forward=1&client_id=" +
            java.net.URLEncoder.encode(prefs.clientId, "UTF-8") +
            (origin?.let { "&origin=" + java.net.URLEncoder.encode(it, "UTF-8") } ?: "") +
            (conversation?.let { "&conversation=" + java.net.URLEncoder.encode(it, "UTF-8") } ?: "")
        val response = Http.post(
            url, take.bytes, take.mime, UPLOAD_READ_TIMEOUT_MS,
            auth = prefs.authHeader(),
        )
        val json = try {
            JSONObject(response.body)
        } catch (e: Exception) {
            JSONObject()
        }
        // The silero-VAD report rides the response when the server's gate ran.
        val speech = speechDetected(json)
        return when (response.code) {
            // 202: accepted, transcription and dispatch continue on the server.
            // 200: the server could not dispatch and only transcribed.
            200, 202 ->
                if (json.optBoolean("forwarded", false)) {
                    result(
                        UploadOutcome.SENT,
                        turnId = json.optString("turn_id").ifEmpty { null },
                        ref = json.optString("ref").ifEmpty { null },
                        conversationVersion = json.optLong("conversation_version", -1),
                        serverSpeech = speech,
                    )
                } else {
                    result(UploadOutcome.AGENT_UNAVAILABLE, serverSpeech = speech)
                }
            // Nothing is published at that URL (wrong env port, or the stack is down).
            404, 502 -> result(UploadOutcome.SERVER_NOT_FOUND, detail = "HTTP ${response.code}")
            422 -> result(UploadOutcome.AUDIO_REJECTED, detail = response.body)
            503 -> result(UploadOutcome.STT_OFF, detail = response.body)
            else -> result(UploadOutcome.SERVER_ERROR, detail = "HTTP ${response.code} ${response.body}")
        }
    }

    companion object {
        /** The 202 is immediate; this only matters when the server falls back to transcribing inline. */
        private const val UPLOAD_READ_TIMEOUT_MS = 30_000
        /** A plain transcribe runs Whisper inline — allow for a slow first decode. */
        private const val TRANSCRIBE_READ_TIMEOUT_MS = 60_000

        /** The server VAD's verdict key — absent (null) when the gate did not run. */
        private fun speechDetected(json: JSONObject): Boolean? =
            if (json.has("speech_detected")) json.optBoolean("speech_detected") else null

        fun result(
            outcome: UploadOutcome,
            turnId: String? = null,
            ref: String? = null,
            conversationVersion: Long = -1,
            serverSpeech: Boolean? = null,
            detail: String? = null,
        ) = UploadResult(
            outcome, SystemClock.elapsedRealtime(), turnId, ref, conversationVersion, serverSpeech, detail,
        )
    }
}
