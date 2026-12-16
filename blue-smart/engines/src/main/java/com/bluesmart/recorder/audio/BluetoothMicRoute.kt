package com.bluesmart.recorder.audio

import android.annotation.SuppressLint
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import androidx.annotation.RequiresApi
import androidx.core.content.ContextCompat
import com.bluesmart.recorder.log.EventLog

/**
 * Opens and closes the Bluetooth headset "call link" (HFP/SCO, or LE Audio)
 * that the headset mic needs.
 *
 * Headsets connected for music use A2DP, which is phone → ear only. Their mic
 * is only usable once the call link is up, which takes ~0.5–3 s and suspends
 * stereo music while open. This class:
 *  - picks the headset's *output* communication device (setCommunicationDevice
 *    rejects input devices, which was the original bug),
 *  - switches the audio mode to IN_COMMUNICATION,
 *  - waits until the platform confirms the route (with a timeout),
 *  - restores everything on [close].
 *
 * All methods must be called on the main thread.
 */
class BluetoothMicRoute(private val context: Context) {

    enum class State { CLOSED, OPENING, OPEN }

    private companion object {
        const val OPEN_TIMEOUT_MS = 4000L
    }

    private val audioManager = context.getSystemService(AudioManager::class.java)
    private val mainHandler = Handler(Looper.getMainLooper())

    var state = State.CLOSED
        private set

    /**
     * Runs once [close] finishes when the platform took the route away
     * while it was OPEN — never on a requested close or a failed open, so
     * re-opening from it cannot loop.
     */
    var onRouteLost: (() -> Unit)? = null

    private var target: AudioDeviceInfo? = null
    private var previousMode = AudioManager.MODE_NORMAL
    private var openStartedAt = 0L
    private var pendingCallbacks = mutableListOf<(Boolean) -> Unit>()
    private var deviceListener: Any? = null // OnCommunicationDeviceChangedListener on API 31+
    private var scoReceiver: BroadcastReceiver? = null

    private val timeout = Runnable {
        EventLog.error(tag = EventLog.AUDIO, message = "bluetooth call link did not open in ${OPEN_TIMEOUT_MS / 1000}s")
        close()
    }

    /**
     * Opens the call link for [input] (a Bluetooth SCO / BLE headset mic).
     * [onResult] runs on the main thread with true once the route is active.
     * If already open, it is called immediately; if opening, it is queued.
     */
    fun open(input: AudioDeviceInfo, onResult: (Boolean) -> Unit) {
        when (state) {
            State.OPEN -> { onResult(true); return }
            State.OPENING -> { pendingCallbacks += onResult; return }
            State.CLOSED -> Unit
        }
        pendingCallbacks += onResult
        state = State.OPENING
        openStartedAt = SystemClock.elapsedRealtime()
        previousMode = audioManager.mode
        EventLog.add(tag = EventLog.AUDIO, message = "opening bluetooth call link for ${input.productName}…")

        val started = if (Build.VERSION.SDK_INT >= 31) openApi31(input) else openLegacy()
        if (!started) {
            close()
            return
        }
        mainHandler.postDelayed(timeout, OPEN_TIMEOUT_MS)
    }

    /** Closes the call link (if any) and restores the previous audio mode. */
    fun close() = close(lost = false)

    @SuppressLint("MissingPermission")
    private fun close(lost: Boolean) {
        if (state == State.CLOSED && target == null && scoReceiver == null) return
        mainHandler.removeCallbacks(timeout)
        val wasOpening = state == State.OPENING
        if (Build.VERSION.SDK_INT >= 31) {
            (deviceListener as? AudioManager.OnCommunicationDeviceChangedListener)?.let {
                audioManager.removeOnCommunicationDeviceChangedListener(it)
            }
            deviceListener = null
            if (target != null) audioManager.clearCommunicationDevice()
        } else {
            scoReceiver?.let { context.unregisterReceiver(it) }
            scoReceiver = null
            @Suppress("DEPRECATION")
            audioManager.stopBluetoothSco()
        }
        audioManager.mode = previousMode
        val wasOpen = state == State.OPEN
        target = null
        state = State.CLOSED
        if (wasOpen) EventLog.add(tag = EventLog.AUDIO, message = "bluetooth call link closed — headset back to music mode")
        // Notify waiters only after the audio mode is restored, so a fallback
        // recording on the built-in mic doesn't start in call mode.
        if (wasOpening) finishOpen(false)
        // Last, with the state already CLOSED — a listener may re-open.
        if (lost) onRouteLost?.invoke()
    }

    @RequiresApi(31)
    @SuppressLint("MissingPermission")
    private fun openApi31(input: AudioDeviceInfo): Boolean {
        val wantedType = if (input.type == AudioDeviceInfo.TYPE_BLE_HEADSET) {
            AudioDeviceInfo.TYPE_BLE_HEADSET
        } else {
            AudioDeviceInfo.TYPE_BLUETOOTH_SCO
        }
        val candidates = audioManager.availableCommunicationDevices.filter { it.type == wantedType }
        val output = candidates.firstOrNull { it.address.isNotEmpty() && it.address == input.address }
            ?: candidates.firstOrNull()
        if (output == null) {
            EventLog.error(tag = EventLog.AUDIO, message = "no bluetooth communication device available (is HFP connected?)")
            return false
        }
        target = output

        val listener = AudioManager.OnCommunicationDeviceChangedListener { device ->
            onCommunicationDeviceChanged(device)
        }
        audioManager.addOnCommunicationDeviceChangedListener(ContextCompat.getMainExecutor(context), listener)
        deviceListener = listener

        audioManager.mode = AudioManager.MODE_IN_COMMUNICATION
        if (!audioManager.setCommunicationDevice(output)) {
            EventLog.error(tag = EventLog.AUDIO, message = "setCommunicationDevice(${output.productName}) rejected")
            return false
        }
        // The route may already be active (e.g. another app holds it).
        if (audioManager.communicationDevice?.id == output.id) {
            mainHandler.post { onCommunicationDeviceChanged(audioManager.communicationDevice) }
        }
        return true
    }

    private fun onCommunicationDeviceChanged(device: AudioDeviceInfo?) {
        val wanted = target ?: return
        val matches = device != null && device.id == wanted.id
        when {
            state == State.OPENING && matches -> {
                mainHandler.removeCallbacks(timeout)
                state = State.OPEN
                EventLog.add(tag = EventLog.AUDIO, message = "bluetooth call link opened in ${SystemClock.elapsedRealtime() - openStartedAt} ms")
                finishOpen(true)
            }
            state == State.OPEN && !matches -> {
                EventLog.error(tag = EventLog.AUDIO, message = "bluetooth call link lost (now: ${device?.productName ?: "none"})")
                close(lost = true)
            }
        }
    }

    /** Pre-Android 12 path: startBluetoothSco + SCO state broadcast. Untested on our device. */
    @Suppress("DEPRECATION")
    private fun openLegacy(): Boolean {
        val receiver = object : BroadcastReceiver() {
            override fun onReceive(ctx: Context, intent: Intent) {
                val scoState = intent.getIntExtra(AudioManager.EXTRA_SCO_AUDIO_STATE, -1)
                if (scoState == AudioManager.SCO_AUDIO_STATE_CONNECTED && state == State.OPENING) {
                    mainHandler.removeCallbacks(timeout)
                    state = State.OPEN
                    EventLog.debug(tag = EventLog.AUDIO, message = "bluetooth SCO connected in ${SystemClock.elapsedRealtime() - openStartedAt} ms")
                    finishOpen(true)
                } else if (scoState == AudioManager.SCO_AUDIO_STATE_DISCONNECTED && state == State.OPEN) {
                    EventLog.error(tag = EventLog.AUDIO, message = "bluetooth SCO disconnected")
                    close(lost = true)
                }
            }
        }
        ContextCompat.registerReceiver(
            context, receiver,
            IntentFilter(AudioManager.ACTION_SCO_AUDIO_STATE_UPDATED),
            ContextCompat.RECEIVER_NOT_EXPORTED
        )
        scoReceiver = receiver
        audioManager.mode = AudioManager.MODE_IN_COMMUNICATION
        audioManager.startBluetoothSco()
        return true
    }

    private fun finishOpen(ok: Boolean) {
        val callbacks = pendingCallbacks
        pendingCallbacks = mutableListOf()
        callbacks.forEach { it(ok) }
    }
}
