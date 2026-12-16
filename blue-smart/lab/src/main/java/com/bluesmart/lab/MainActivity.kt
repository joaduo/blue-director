package com.bluesmart.lab

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import com.bluesmart.lab.stt.SttAutomation
import com.bluesmart.lab.ui.LabShell
import com.bluesmart.recorder.recordings.Recordings
import com.bluesmart.recorder.ui.theme.BlueSmartTheme

class MainActivity : ComponentActivity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        Recordings.dir(this) // creates the dir early so adb pushes find it
        setContent {
            BlueSmartTheme {
                LabShell()
            }
        }
        requestNeededPermissions()
        handleAutomation(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleAutomation(intent)
    }

    /** adb-driven STT runs; debug builds only, since this activity is exported. */
    private fun handleAutomation(intent: Intent?) {
        if (BuildConfig.DEBUG && SttAutomation.handles(intent)) SttAutomation.handle(this, intent!!)
    }

    private fun requestNeededPermissions() {
        val needed = mutableListOf(Manifest.permission.RECORD_AUDIO)
        if (Build.VERSION.SDK_INT >= 31) needed += Manifest.permission.BLUETOOTH_CONNECT
        val missing = needed.filter {
            ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
        }
        if (missing.isNotEmpty()) {
            ActivityCompat.requestPermissions(this, missing.toTypedArray(), 42)
        }
    }
}
