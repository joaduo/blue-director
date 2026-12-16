package com.bluesmart.lab.stt

import android.content.Context
import android.content.Intent
import android.util.Log
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.recordings.Recordings
import com.bluesmart.recorder.stt.EngineKind
import com.bluesmart.recorder.stt.RunSpec
import com.bluesmart.recorder.stt.SourceKind
import com.bluesmart.recorder.stt.SttHub
import com.bluesmart.recorder.stt.SttOptions
import com.bluesmart.recorder.stt.SttPrefs
import com.bluesmart.recorder.stt.describe
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/**
 * adb-driven STT runs (debug builds only, see MainActivity). Requests are
 * queued and run one at a time; results go to the JSON sidecars and to
 * logcat (tag [SttHub.LOG_TAG]) as `STT_RESULT {...}` / `STT_DONE {...}`.
 *
 * ```
 * adb shell am start -n com.bluesmart.lab/.MainActivity \
 *   -a com.bluesmart.lab.action.STT_RUN \
 *   --es engine android-ondevice --es file rec_x.wav --es languages es-AR,en-US --es runId r1
 * ```
 */
object SttAutomation {

    private const val PREFIX = "com.bluesmart.lab.action."
    const val ACTION_RUN = PREFIX + "STT_RUN"
    const val ACTION_DIAGNOSTICS = PREFIX + "STT_DIAGNOSTICS"
    const val ACTION_DOWNLOAD = PREFIX + "STT_DOWNLOAD"

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val queue = Channel<suspend () -> Unit>(Channel.UNLIMITED)

    init {
        scope.launch { for (job in queue) runCatching { job() }.onFailure { log("STT_FAIL", JSONObject().put("error", it.describe())) } }
    }

    fun handles(intent: Intent?) = intent?.action in setOf(ACTION_RUN, ACTION_DIAGNOSTICS, ACTION_DOWNLOAD)

    fun handle(context: Context, intent: Intent) {
        val app = context.applicationContext
        val runId = intent.getStringExtra("runId") ?: "run-${System.currentTimeMillis()}"
        EventLog.add("automation: ${intent.action?.substringAfterLast('.')} runId=$runId")
        when (intent.action) {
            ACTION_RUN -> queue.trySend { run(app, intent, runId) }
            ACTION_DIAGNOSTICS -> queue.trySend { diagnostics(app, runId) }
            ACTION_DOWNLOAD -> queue.trySend { download(app, intent, runId) }
        }
    }

    private suspend fun run(context: Context, intent: Intent, runId: String) {
        val hub = SttHub.get(context)
        val prefs = SttPrefs(context)
        val engineArg = intent.getStringExtra("engine") ?: "all"
        val kinds = if (engineArg == "all") EngineKind.entries else listOfNotNull(EngineKind.fromId(engineArg))
        if (kinds.isEmpty()) return done(runId, 0, listOf("unknown engine '$engineArg'"))

        val fileArg = intent.getStringExtra("file")
        val source = SourceKind.fromId(intent.getStringExtra("source") ?: "")
            ?: if (fileArg != null) SourceKind.RECORDING else SourceKind.PHONE_MIC
        val file = fileArg?.let { File(Recordings.dir(context), it) }
        if (source == SourceKind.RECORDING && (file == null || !file.exists())) {
            return done(runId, 0, listOf("file not found: ${fileArg ?: "(none)"}"))
        }
        val optionsArg = intent.getStringExtra("options")?.let { runCatching { JSONObject(it) }.getOrNull() }
        val seconds = intent.getIntExtra("seconds", 10)

        var attempts = 0
        val errors = mutableListOf<String>()
        for (kind in kinds) {
            val languages = intent.getStringExtra("languages")?.split(',')?.map { it.trim() }?.filter { it.isNotEmpty() }
                ?: prefs.languages(kind).ifEmpty { listOf(defaultLanguage(kind)) }
            val base = prefs.options(kind)
            val options = optionsArg?.let { SttOptions.fromJson(it, base) } ?: base
            val spec = RunSpec(kind, source, languages, options, file, runId, maxSeconds = seconds.takeIf { source != SourceKind.RECORDING })
            hub.run(spec).forEach { a ->
                attempts++
                a.error?.let { errors += "${a.engineDetail}: ${it.code}" }
            }
        }
        done(runId, attempts, errors)
    }

    private suspend fun diagnostics(context: Context, runId: String) {
        val hub = SttHub.get(context)
        val root = JSONObject().put("runId", runId)
        for (kind in EngineKind.entries) {
            val engine = hub.engine(kind)
            val diag = JSONObject()
            engine.diagnostics().forEach { (k, v) -> diag.put(k, toJson(v)) }
            val langs = runCatching { engine.languages(SttPrefs(context).options(kind)) }.getOrElse { emptyList() }
            diag.put("languages", JSONArray(langs.map { JSONObject().put("tag", it.tag).put("status", it.status.label) }))
            root.put(kind.id, diag)
        }
        val dir = File(context.getExternalFilesDir(null) ?: context.filesDir, "stt").apply { mkdirs() }
        val out = File(dir, "diagnostics-$runId.json")
        withContext(Dispatchers.IO) { out.writeText(root.toString(2)) }
        log("STT_DIAG", JSONObject().put("runId", runId).put("file", out.absolutePath))
        done(runId, 0, emptyList())
    }

    private suspend fun download(context: Context, intent: Intent, runId: String) {
        val hub = SttHub.get(context)
        val kind = EngineKind.fromId(intent.getStringExtra("engine") ?: "")
            ?: return done(runId, 0, listOf("unknown engine"))
        val languages = intent.getStringExtra("languages")?.split(',')?.map { it.trim() }.orEmpty()
        val options = intent.getStringExtra("options")
            ?.let { SttOptions.fromJson(JSONObject(it), SttPrefs(context).options(kind)) }
            ?: SttPrefs(context).options(kind)
        hub.engine(kind).download(languages, options).collect { msg ->
            EventLog.debug("stt download (${kind.id}): $msg")
            log("STT_DOWNLOAD", JSONObject().put("runId", runId).put("message", msg))
        }
        done(runId, 0, emptyList())
    }

    private fun done(runId: String, attempts: Int, errors: List<String>) {
        log("STT_DONE", JSONObject().put("runId", runId).put("attempts", attempts).put("errors", JSONArray(errors)))
    }

    private fun log(kind: String, json: JSONObject) {
        Log.i(SttHub.LOG_TAG, "$kind $json")
    }

    private fun toJson(v: Any?): Any = when (v) {
        null -> JSONObject.NULL
        is Collection<*> -> JSONArray(v.map { toJson(it) })
        else -> v
    }

    fun defaultLanguage(kind: EngineKind): String =
        if (kind == EngineKind.MLKIT) "en-US" else java.util.Locale.getDefault().toLanguageTag()
}
