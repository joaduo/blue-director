package com.bluesmart.recorder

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
import androidx.lifecycle.lifecycleScope
import com.bluesmart.recorder.recordings.Recordings
import com.bluesmart.recorder.service.RecordingMediaService
import com.bluesmart.recorder.service.ServiceStatus
import com.bluesmart.recorder.stt.MicBusy
import com.bluesmart.recorder.ui.AppShell
import com.bluesmart.recorder.ui.theme.BlueSmartTheme
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.launch

class MainActivity : ComponentActivity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        Recordings.dir(this) // creates the dir and migrates old takes early
        setContent {
            BlueSmartTheme {
                AppShell(onExit = ::exit)
            }
        }
        requestNeededPermissions()
        // Live STT runs in :engines must yield while the recorder owns the mic.
        lifecycleScope.launch {
            ServiceStatus.state.map { it.recording }.distinctUntilChanged()
                .collectLatest { MicBusy.set(it) }
        }
    }

    /** Drawer "Exit": stops the service and closes the app. */
    private fun exit() {
        stopService(Intent(this, RecordingMediaService::class.java))
        finish()
    }

    private fun requestNeededPermissions() {
        val needed = mutableListOf(
            Manifest.permission.RECORD_AUDIO,
            Manifest.permission.SEND_SMS,
            Manifest.permission.RECEIVE_SMS,
        )
        if (Build.VERSION.SDK_INT >= 33) needed += Manifest.permission.POST_NOTIFICATIONS
        if (Build.VERSION.SDK_INT >= 31) needed += Manifest.permission.BLUETOOTH_CONNECT
        val missing = needed.filter {
            ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
        }
        if (missing.isNotEmpty()) {
            ActivityCompat.requestPermissions(this, missing.toTypedArray(), 42)
        }
    }
}
