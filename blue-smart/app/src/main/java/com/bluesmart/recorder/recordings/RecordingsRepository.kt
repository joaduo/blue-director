package com.bluesmart.recorder.recordings

import android.content.Context
import android.content.Intent
import android.media.MediaPlayer
import androidx.core.content.FileProvider
import com.bluesmart.recorder.log.EventLog
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import java.io.File

data class RecordingFile(val file: File, val sizeBytes: Long, val hasTranscript: Boolean = false) {
    val name: String get() = file.name
    /** JSON sidecar with STT attempts (see stt/TranscriptStore). */
    val sidecar: File get() = File(file.parentFile, file.nameWithoutExtension + ".json")
}

/** Lists, plays, shares and deletes the WAV takes saved by the service. */
class RecordingsRepository(context: Context) {

    private val appContext = context.applicationContext
    private val dir get() = Recordings.dir(appContext)
    private var player: MediaPlayer? = null

    private val _files = MutableStateFlow<List<RecordingFile>>(emptyList())

    /** Newest first. */
    val files: StateFlow<List<RecordingFile>> = _files.asStateFlow()

    init {
        refresh()
    }

    fun refresh() {
        _files.value = dir.listFiles { f -> f.extension == "wav" }
            ?.sortedByDescending { it.lastModified() }
            ?.map { RecordingFile(it, it.length()).let { r -> r.copy(hasTranscript = r.sidecar.exists()) } }
            ?: emptyList()
    }

    fun delete(recording: RecordingFile) {
        if (recording.file.delete()) EventLog.add("deleted ${recording.name}")
        else EventLog.add("could not delete ${recording.name}")
        if (recording.sidecar.exists() && recording.sidecar.delete()) EventLog.add("deleted ${recording.sidecar.name}")
        refresh()
    }

    fun play(recording: RecordingFile) {
        player?.release()
        player = try {
            MediaPlayer().apply {
                setDataSource(recording.file.absolutePath)
                prepare()
                start()
            }
        } catch (e: Exception) {
            EventLog.add("could not play ${recording.name}: ${e.message}")
            null
        }
        if (player != null) EventLog.add("playing ${recording.name}")
    }

    /** ACTION_SEND intent for [recording]; start it from an activity context. */
    fun shareIntent(recording: RecordingFile): Intent {
        val uri = FileProvider.getUriForFile(
            appContext, "${appContext.packageName}.fileprovider", recording.file
        )
        return Intent(Intent.ACTION_SEND).apply {
            type = "audio/wav"
            putExtra(Intent.EXTRA_STREAM, uri)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
    }

    fun release() {
        player?.release()
        player = null
    }
}
