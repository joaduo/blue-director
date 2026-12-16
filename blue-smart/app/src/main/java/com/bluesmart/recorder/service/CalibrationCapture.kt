package com.bluesmart.recorder.service

import android.app.Service
import android.media.AudioDeviceInfo
import android.media.MediaRecorder
import com.bluesmart.recorder.audio.BluetoothMicRoute
import com.bluesmart.recorder.audio.CallLink
import com.bluesmart.recorder.audio.DiscardSink
import com.bluesmart.recorder.audio.MicPicker
import com.bluesmart.recorder.audio.SpeechGate
import com.bluesmart.recorder.audio.VoiceRecorder
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.silenceThreshold
import com.bluesmart.recorder.blue.thresholdEnabled
import com.bluesmart.recorder.log.EventLog

/**
 * The calibrate button opens the mic only to measure: a gate analyzes
 * every frame for the level meter, but the discard sink under it keeps
 * nothing — no take, nothing is saved, transcribed or sent, and the
 * take state machine stays idle (the hands-free loop does not fire
 * either: the loop's gate excludes a running calibration).
 * [Host] is the service back-channel for permissions, prefs and the
 * call-link reconcile.
 */
internal class CalibrationCapture(
    private val service: Service,
    private val host: Host,
) {
    interface Host {
        fun hasMicPermission(): Boolean
        fun hasBluetoothConnectPermission(): Boolean
        fun bluePrefs(): BluePrefs
        fun reconcileCallLink()
    }

    private var calibrationRecorder: VoiceRecorder? = null

    /** A measure capture is open (a take tracking the flag does not count). */
    fun capturing(): Boolean = calibrationRecorder != null
    /** Its gate: the slider retunes the meter's voice cut live. */
    private var calibrationGate: SpeechGate? = null

    /** The slider retunes a measurement in flight — see the prefs listener. */
    fun retune(rms: Float) {
        calibrationGate?.activity?.minRms = rms
    }

    fun toggle() {
        if (ServiceStatus.current.calibrating) stop() else start()
    }

    fun start() {
        if (ServiceStatus.current.calibrating) return
        if (ServiceStatus.current.recording) {
            // A real take is open: its gate already feeds the meter — the
            // slider ratchets on its levels, no second capture needed.
            ServiceStatus.update { it.copy(calibrating = true) }
            EventLog.add(tag = EventLog.AUDIO, message = "calibration: tracking the open take")
            return
        }
        if (!host.hasMicPermission()) {
            EventLog.error(tag = EventLog.AUDIO, message = "RECORD_AUDIO not granted — open the app and grant it")
            return
        }
        ServiceStatus.update { it.copy(calibrating = true) }
        EventLog.add(tag = EventLog.AUDIO, message = "calibration: measuring the mic (no take)")
        val device = MicPicker.resolveDevice(service)
        when {
            !MicPicker.isBluetoothMic(device) -> begin(device, bluetooth = false)
            !host.hasBluetoothConnectPermission() -> {
                EventLog.error(tag = EventLog.AUDIO, message = "BLUETOOTH_CONNECT not granted — measuring the phone mic")
                begin(null, bluetooth = false)
            }
            CallLink.state == BluetoothMicRoute.State.OPEN -> {
                CallLink.acquire(service, RecordingMediaService.CALL_LINK_HOLDER, device!!) {}
                begin(device, bluetooth = true)
            }
            else -> {
                CallLink.acquire(service, RecordingMediaService.CALL_LINK_HOLDER, device!!) { ok ->
                    // Stopped, or a take took the mic, while the link opened.
                    if (!ServiceStatus.current.calibrating || calibrationRecorder != null) return@acquire
                    if (ok) {
                        begin(device, bluetooth = true)
                    } else {
                        EventLog.error(tag = EventLog.AUDIO, message = "bluetooth mic unavailable — measuring the phone mic")
                        begin(null, bluetooth = false)
                    }
                }
            }
        }
    }

    /**
     * Opens the mic for measurement only: the gate reports each frame to
     * the level meter but a discard sink keeps nothing. No beeps — a
     * measurement is not a take.
     */
    private fun begin(device: AudioDeviceInfo?, bluetooth: Boolean) {
        val rec = VoiceRecorder(service)
        val gate = SpeechGate(
            DiscardSink(),
            voiceRms = if (host.bluePrefs().thresholdEnabled) host.bluePrefs().silenceThreshold / 1000f else 0f,
            maxPauseMs = 0,
        )
        gate.onFrame = { rms, voice ->
            ServiceStatus.setMicLevel(
                MicLevel(
                    rms, gate.activity.enterRms, voice,
                    quietMs = 0L, quietLimitMs = 0L, vadVoiced = false,
                    floorRms = gate.activity.floor, measuring = true,
                )
            )
        }
        try {
            if (bluetooth) {
                // VOICE_COMMUNICATION is the source the platform routes to the call link.
                rec.start(device, MediaRecorder.AudioSource.VOICE_COMMUNICATION, VoiceRecorder.BLUETOOTH_RATES, gate)
            } else {
                rec.start(device, MediaRecorder.AudioSource.MIC, VoiceRecorder.SPEECH_RATES, gate)
            }
            calibrationRecorder = rec
            calibrationGate = gate
            EventLog.add(tag = EventLog.AUDIO, message =
                "calibration: measuring ${device?.productName ?: "default"}" +
                    if (bluetooth) " (call link)" else ""
            )
        } catch (e: Exception) {
            EventLog.error(tag = EventLog.AUDIO, message = "calibration capture failed: ${e.message}")
            stop()
        }
    }

    /** Closes the measurement capture; the threshold the ratchet reached stays. */
    fun stop() {
        calibrationRecorder?.let {
            try {
                it.stop()
            } catch (e: Exception) {
                EventLog.error(tag = EventLog.AUDIO, message = "error stopping the calibration capture: ${e.message}")
            }
        }
        calibrationRecorder = null
        calibrationGate = null
        if (!ServiceStatus.current.calibrating) return
        ServiceStatus.update { it.copy(calibrating = false) }
        // A take may be feeding the meter — only clear it when nothing is.
        if (!ServiceStatus.current.recording) ServiceStatus.setMicLevel(null)
        host.reconcileCallLink()
        EventLog.add(tag = EventLog.AUDIO, message = "calibration: off")
    }
}
