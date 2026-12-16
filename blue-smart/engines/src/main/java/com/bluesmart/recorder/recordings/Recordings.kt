package com.bluesmart.recorder.recordings

import android.content.Context
import com.bluesmart.recorder.log.EventLog
import java.io.File

/**
 * Where takes (WAV) and their sidecars (JSON) live: app-specific external
 * storage, `/sdcard/Android/data/<pkg>/files/recordings/`. The app needs no
 * permission, other apps can't read it, and `adb pull` / `adb push` reach it
 * directly. Falls back to internal storage if external storage is missing.
 */
object Recordings {

    private const val DIR = "recordings"
    @Volatile private var resolved: File? = null

    fun dir(context: Context): File {
        resolved?.let { return it }
        synchronized(this) {
            resolved?.let { return it }
            val app = context.applicationContext
            val external = app.getExternalFilesDir(DIR)
            val dir = if (external != null && (external.isDirectory || external.mkdirs())) {
                migrateFrom(File(app.filesDir, DIR), external)
                external
            } else {
                EventLog.add("external storage unavailable — keeping recordings in internal storage")
                File(app.filesDir, DIR).apply { mkdirs() }
            }
            resolved = dir
            return dir
        }
    }

    /** One-time move of takes recorded before the switch to external storage. */
    private fun migrateFrom(old: File, target: File) {
        val files = old.listFiles()?.filter { it.isFile } ?: return
        if (files.isEmpty()) return
        var moved = 0
        files.forEach { file ->
            val dest = File(target, file.name)
            if (dest.exists()) return@forEach
            if (file.renameTo(dest) || (runCatching { file.copyTo(dest) }.isSuccess && file.delete())) moved++
        }
        EventLog.add("moved $moved of ${files.size} recordings to ${target.absolutePath}")
        old.delete() // only succeeds if empty
    }
}
