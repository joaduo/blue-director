package com.bluesmart.recorder.stt

import android.content.Context
import android.os.Build
import com.bluesmart.recorder.audio.WavFile
import com.bluesmart.recorder.recordings.Recordings
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.time.OffsetDateTime
import java.time.format.DateTimeFormatter

/** Summary of one attempt, read back from a sidecar (for lists and comparisons). */
data class AttemptSummary(
    val id: String,
    val runId: String?,
    val at: String,
    val engine: String,
    val mode: String,
    val audio: String,
    val languages: List<String>,
    val detectedLanguage: String?,
    val text: String,
    val topConfidence: Double?,
    val finalAfterEndMs: Long?,
    val finalMs: Long?,
    val rtf: Double?,
    val error: String?,
)

data class Transcript(val sidecar: File, val audioFile: String?, val attempts: List<AttemptSummary>)

/**
 * JSON sidecars next to each WAV (`rec_x.wav` → `rec_x.json`) collecting
 * every STT attempt made on that audio. Writes are atomic (temp + rename).
 */
class TranscriptStore(context: Context) {

    private val appContext = context.applicationContext
    private val dir get() = Recordings.dir(appContext)

    fun sidecarFor(wav: File): File = File(wav.parentFile, wav.nameWithoutExtension + ".json")

    /** Appends [attempt] to [wav]'s sidecar (created on first use) and returns the sidecar. */
    @Synchronized
    fun append(wav: File, source: String, device: String?, attempt: Attempt): File {
        val sidecar = sidecarFor(wav)
        val root = if (sidecar.exists()) JSONObject(sidecar.readText()) else newRoot(wav, source, device)
        val attempts = root.optJSONArray("attempts") ?: JSONArray().also { root.put("attempts", it) }
        attempts.put(attempt.toJson().put("id", "a${attempts.length() + 1}"))
        write(sidecar, root)
        return sidecar
    }

    /** For engine-mic sessions (no audio): a standalone JSON named after the session. */
    @Synchronized
    fun appendWithoutAudio(name: String, attempt: Attempt): File {
        val sidecar = File(dir, "$name.json")
        val root = if (sidecar.exists()) JSONObject(sidecar.readText()) else JSONObject()
            .put("audio", JSONObject.NULL)
            .put("device", deviceJson())
            .put("attempts", JSONArray())
        root.getJSONArray("attempts").put(attempt.toJson().put("id", "a${root.getJSONArray("attempts").length() + 1}"))
        write(sidecar, root)
        return sidecar
    }

    fun read(sidecar: File): Transcript? = runCatching {
        val root = JSONObject(sidecar.readText())
        val audio = root.optJSONObject("audio")?.optString("file")?.takeIf { it.isNotEmpty() }
        val arr = root.optJSONArray("attempts") ?: JSONArray()
        Transcript(sidecar, audio, (0 until arr.length()).map { summary(arr.getJSONObject(it)) })
    }.getOrNull()

    /** All sidecars, newest first. */
    fun list(): List<Transcript> =
        dir.listFiles { f -> f.extension == "json" }
            ?.sortedByDescending { it.lastModified() }
            ?.mapNotNull(::read)
            ?: emptyList()

    private fun summary(a: JSONObject): AttemptSummary {
        val result = a.optJSONObject("result")
        val metrics = a.optJSONObject("metrics")
        val langs = a.optJSONArray("languages")
        return AttemptSummary(
            id = a.optString("id"),
            runId = a.optNullableString("runId"),
            at = a.optString("at"),
            engine = a.optString("engine"),
            mode = a.optString("mode"),
            audio = a.optString("audio"),
            languages = (0 until (langs?.length() ?: 0)).map { langs!!.getString(it) },
            detectedLanguage = a.optNullableString("detectedLanguage"),
            text = result?.optString("text").orEmpty(),
            topConfidence = result?.optJSONArray("alternatives")?.optJSONObject(0)
                ?.let { if (it.isNull("confidence")) null else it.optDouble("confidence") },
            finalAfterEndMs = metrics?.optNullableLong("finalAfterEndMs"),
            finalMs = metrics?.optNullableLong("finalMs"),
            rtf = metrics?.let { if (it.isNull("rtf")) null else it.optDouble("rtf") },
            error = a.optJSONObject("error")?.optString("code"),
        )
    }

    private fun newRoot(wav: File, source: String, device: String?): JSONObject {
        val info = runCatching { WavFile.readInfo(wav) }.getOrNull()
        return JSONObject()
            .put(
                "audio", JSONObject()
                    .put("file", wav.name)
                    .put("durationMs", info?.durationMs ?: JSONObject.NULL)
                    .put("sampleRate", info?.sampleRate ?: JSONObject.NULL)
                    .put("channels", info?.channels ?: JSONObject.NULL)
                    .put("source", source)
                    .put("device", device ?: JSONObject.NULL)
                    .put("createdAt", isoTime(wav.lastModified()))
            )
            .put("device", deviceJson())
            .put("attempts", JSONArray())
    }

    private fun deviceJson() = JSONObject()
        .put("manufacturer", Build.MANUFACTURER)
        .put("model", Build.MODEL)
        .put("sdk", Build.VERSION.SDK_INT)
        .put("app", runCatching {
            appContext.packageManager.getPackageInfo(appContext.packageName, 0).versionName
        }.getOrNull() ?: JSONObject.NULL)

    private fun write(file: File, json: JSONObject) {
        val tmp = File(file.parentFile, file.name + ".tmp")
        tmp.writeText(json.toString(2))
        if (!tmp.renameTo(file)) {
            file.delete()
            tmp.renameTo(file)
        }
    }

    companion object {
        fun isoTime(millis: Long = System.currentTimeMillis()): String =
            OffsetDateTime.ofInstant(java.time.Instant.ofEpochMilli(millis), java.time.ZoneId.systemDefault())
                .format(DateTimeFormatter.ISO_OFFSET_DATE_TIME)
    }
}

private fun JSONObject.optNullableString(key: String): String? =
    if (isNull(key)) null else optString(key).takeIf { it.isNotEmpty() }

private fun JSONObject.optNullableLong(key: String): Long? =
    if (isNull(key)) null else optLong(key)
