package com.bluesmart.recorder.service

import android.app.Service
import com.bluesmart.recorder.R
import com.bluesmart.recorder.audio.BluetoothMicRoute
import com.bluesmart.recorder.audio.CallLink
import com.bluesmart.recorder.audio.MicPicker
import com.bluesmart.recorder.audio.Take
import com.bluesmart.recorder.audio.VoiceRecorder
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BlueReplies
import com.bluesmart.recorder.blue.BlueUploader
import com.bluesmart.recorder.blue.DetectionLog
import com.bluesmart.recorder.blue.HandsFree
import com.bluesmart.recorder.blue.TakeOrigin
import com.bluesmart.recorder.blue.UploadOutcome
import com.bluesmart.recorder.blue.UploadResult
import com.bluesmart.recorder.blue.handsFree
import com.bluesmart.recorder.log.EventLog
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.launch

/**
 * The blue-mode send path: takes go to the voice server (which forwards
 * them to the agent) or — hands-free on — are transcribed first and
 * submitted over the bus so the turn keeps this phone as its owner.
 * [Host] is the service back-channel for replies, prefs, the loop brake
 * and the card/notification refresh.
 */
internal class BlueTakePipeline(
    private val service: Service,
    private val scope: CoroutineScope,
    private val host: Host,
) {
    interface Host {
        fun replies(): BlueReplies?
        fun uploader(): BlueUploader
        fun bluePrefs(): BluePrefs
        fun hasBluetoothConnectPermission(): Boolean
        fun pauseHandsFree(reason: String)
        fun resumeHandsFree()
        fun noteSilentTake()
        fun refreshMediaState()
        fun postDelayed(action: Runnable, delayMs: Long)
    }

    /** A take kept after a transient send failure: the blob plus what its resend needs. */
    private data class PendingRetry(
        val take: Take.BlobTake,
        val origin: TakeOrigin?,
        val atLimit: Boolean,
        /** Conversation the take was dictated in — the resend pins itself to it again. */
        val conversation: String?,
    )

    /** Last take whose send failed transiently — kept for a manual resend; a newer failure replaces it. */
    private var pendingRetry: PendingRetry? = null

    /**
     * Uploads [take] in the background; a new take can start meanwhile. The
     * send goes out at once, pinned to [conversation] (the ref followed when
     * the take started): the server's per-conversation queue holds it behind
     * a running turn there — the phone no longer serializes sends itself.
     */
    fun sendTake(
        take: Take.BlobTake,
        result: VoiceRecorder.Result,
        origin: TakeOrigin?,
        atLimit: Boolean,
        conversation: String?,
    ) {
        val rejected = when {
            result.peak == 0 -> UploadOutcome.MIC_BLOCKED
            result.seconds < MIN_TAKE_SECONDS -> UploadOutcome.TOO_SHORT
            !result.voiced -> UploadOutcome.SILENT
            else -> null
        }
        if (rejected != null) {
            host.noteSilentTake()
            reportUpload(BlueUploader.result(rejected), origin, atLimit, take, conversation)
            return
        }
        if (host.bluePrefs().handsFree) {
            // Transcribes now; the prompt itself queues if a turn is still open.
            ServiceStatus.update { it.copy(uploads = it.uploads + 1) }
            sendHandsFreeTake(take, origin, atLimit, conversation)
            return
        }
        dispatchTake(take, origin, atLimit, conversation)
    }

    /** Uploads [take] to the voice server, which forwards it to the agent. */
    private fun dispatchTake(take: Take.BlobTake, origin: TakeOrigin?, atLimit: Boolean, conversation: String?) {
        ServiceStatus.update { it.copy(uploads = it.uploads + 1) }
        scope.launch {
            val upload = host.uploader().upload(take, origin?.packageName, conversation)
            ServiceStatus.update { it.copy(uploads = it.uploads - 1) }
            reportUpload(upload, origin, atLimit, take, conversation)
        }
    }

    /**
     * The notification's (or the app's) resend: the kept blob goes out again
     * down the path the hands-free flag picks now — manual uploads straight,
     * hands-free re-runs transcribe + the bus submit, whose fallback uploads.
     */
    fun retryPendingTake() {
        val pending = pendingRetry ?: return
        pendingRetry = null
        ServiceStatus.update { it.copy(retryPending = false) }
        EventLog.add(tag = EventLog.AUDIO, message = "blue: resending the failed take (${pending.take.bytes.size / 1024} KB)")
        host.refreshMediaState()
        // A resend the user asked for wakes a paused loop like a fresh
        // take does; a new failure brakes it again when it is reported.
        host.resumeHandsFree()
        if (host.bluePrefs().handsFree) {
            ServiceStatus.update { it.copy(uploads = it.uploads + 1) }
            sendHandsFreeTake(pending.take, pending.origin, pending.atLimit, pending.conversation)
        } else {
            dispatchTake(pending.take, pending.origin, pending.atLimit, pending.conversation)
        }
    }

    /**
     * Hands-free take: transcribe first — the "stop"/"parar" check needs the
     * text before the take can become a turn — then submit the prompt over our
     * own bus socket, which gives the turn the same owner as a forwarded take
     * (the reply is assigned to this phone). When the bus is down the blob is
     * re-uploaded with `forward=1`: the voice server submits it on our behalf.
     */
    private fun sendHandsFreeTake(take: Take.BlobTake, origin: TakeOrigin?, atLimit: Boolean, conversation: String?) {
        scope.launch {
            try {
                sendHandsFreeTake0(take, origin, atLimit, conversation)
            } catch (e: Exception) { // an unexpected failure must not wedge the loop's upload gate
                EventLog.error(tag = EventLog.AUDIO, message = "hands-free take failed: ${e.message}")
                reportUpload(
                    BlueUploader.result(UploadOutcome.SERVER_ERROR, detail = e.message),
                    origin, atLimit, take, conversation,
                )
            } finally {
                ServiceStatus.update { it.copy(uploads = it.uploads - 1) }
            }
        }
    }

    private suspend fun sendHandsFreeTake0(take: Take.BlobTake, origin: TakeOrigin?, atLimit: Boolean, conversation: String?) {
        val transcribed = host.uploader().transcribe(take)
        val text = transcribed.transcript?.trim()
        when {
            text == null ->
                reportUpload(
                    BlueUploader.result(
                        transcribed.outcome, serverSpeech = transcribed.serverSpeech,
                        detail = transcribed.detail,
                    ),
                    origin, atLimit, take, conversation,
                )
            text.isEmpty() -> {
                // Whisper found no words. When the server's VAD also heard
                // only silence the take pauses the loop like a local reject;
                // otherwise it had voice and the loop carries on.
                if (transcribed.serverSpeech == false) host.noteSilentTake()
                reportUpload(
                    BlueUploader.result(UploadOutcome.SILENT, serverSpeech = transcribed.serverSpeech),
                    origin, atLimit, take, conversation,
                )
            }
            HandsFree.isStopWord(text) -> {
                // "stop"/"parar" cuts the loop — the take never becomes a turn.
                host.bluePrefs().handsFree = false
                EventLog.add(tag = EventLog.AUDIO, message = "hands-free: \"$text\" — loop off")
                host.replies()?.announce(service.getString(R.string.blue_hands_free_stopped))
            }
            else -> {
                val turnId = java.util.UUID.randomUUID().toString().take(8)
                // Out at once — a turn running in [conversation] makes the
                // server queue the prompt there instead of dropping it into
                // whatever conversation is current by then.
                submitTranscribed(text, turnId, take, origin, atLimit, transcribed.serverSpeech, conversation)
            }
        }
    }

    /**
     * Submits a transcribed hands-free take as a prompt over the bus, pinned
     * to [conversation] (the ref the take was dictated in); the voice server
     * forwards the audio itself — pinned the same — when the bus is offline.
     */
    private suspend fun submitTranscribed(
        text: String,
        turnId: String,
        take: Take.BlobTake,
        origin: TakeOrigin?,
        atLimit: Boolean,
        serverSpeech: Boolean?,
        conversation: String?,
    ) {
        if (host.replies()?.submitPrompt(text, turnId, conversation) == true) {
            reportUpload(
                BlueUploader.result(UploadOutcome.SENT, turnId, conversation ?: host.replies()?.conversationRef, serverSpeech = serverSpeech),
                origin, atLimit, take, conversation,
            )
        } else {
            val upload = host.uploader().upload(take, origin?.packageName, conversation)
            reportUpload(upload, origin, atLimit, take, conversation)
        }
    }

    /** Shows the outcome on the blue screen and says it aloud; a sent take's reply is then followed. */
    fun reportUpload(
        upload: UploadResult,
        origin: TakeOrigin?,
        atLimit: Boolean,
        take: Take.BlobTake? = null,
        conversation: String? = null,
    ) {
        if (take != null && upload.outcome.retryable) {
            // Kept for a manual resend — the notification and the app offer
            // it until a retry sends it or a newer failure replaces it.
            pendingRetry = PendingRetry(take, origin, atLimit, conversation)
            ServiceStatus.update { it.copy(retryPending = true) }
            host.refreshMediaState()
        }
        // A transient failure is said aloud once — the loop must not spin
        // record → fail → speak → rearm while the server stays down. The
        // brake holds until a user take or a resend lifts it.
        if (upload.outcome.retryable) host.pauseHandsFree("send failed")
        ServiceStatus.update { it.copy(lastUpload = upload) }
        DetectionLog.add(upload)
        val phrase = service.getString(upload.outcome.label)
        val line = "blue: " + (if (upload.ok) "sent" else "error, $phrase") +
            (upload.turnId?.let { " (turn $it)" } ?: "") +
            (upload.ref?.let { " → $it" } ?: "") +
            (upload.detail?.let { " — $it" } ?: "")
        if (upload.ok) EventLog.add(tag = EventLog.AUDIO, message = line) else EventLog.error(tag = EventLog.AUDIO, message = line)
        host.replies()?.onUpload(upload, origin?.packageName, atLimit, conversation)
    }

    /**
     * "Keep call mode" wants the link held right now. The decision keys off
     * the persisted mic selection, not the live device — a Bluetooth input
     * blinking out of `getDevices` for a moment is not the user picking
     * another mic, and must not bounce the link.
     */
    fun keepCallModeWanted(): Boolean =
        !ServiceStatus.current.musicMode &&
            MicPicker.keepCallMode(service) &&
            MicPicker.savedIsBluetooth(service) &&
            host.hasBluetoothConnectPermission()

    /**
     * Keeps the call-link holders matching the current context: "keep
     * headset in call mode" holds the link while the saved mic is
     * Bluetooth, and the interrupt's conversation-span hold is re-opened if
     * the route was lost mid-span. Holds are only dropped on real context
     * changes — music mode entered, a non-Bluetooth mic picked, the switch
     * turned off, the permission gone — never because the live device
     * lookup failed for a moment: then the hold is simply [CallLink.retain]ed
     * until the mic resolves again. Under music mode the teardown owns the
     * link — queued speech may still be draining over it. Never changes
     * anything in the middle of a take.
     *
     * [callLinkReleaseDelayMs] defers only the [RecordingMediaService.CALL_LINK_HOLDER]
     * release — a take's stop beep is still draining over the route — by re-running
     * the whole reconcile later, so a changed context (new take, keep call
     * mode switched on) is picked up instead of releasing blind.
     */
    fun reconcileCallLink(callLinkReleaseDelayMs: Long = 0) {
        if (ServiceStatus.current.recording) return
        val device = MicPicker.resolveDevice(service)
        val bluetooth = MicPicker.isBluetoothMic(device) && host.hasBluetoothConnectPermission()
        if (!ServiceStatus.current.musicMode) {
            if (bluetooth) {
                if (CallLink.isHeldBy(RecordingMediaService.INTERRUPT_LINK_HOLDER) &&
                    CallLink.state == BluetoothMicRoute.State.CLOSED
                ) {
                    // The route was lost mid-span — the hold still stands.
                    CallLink.acquire(service, RecordingMediaService.INTERRUPT_LINK_HOLDER, device!!) {}
                }
            } else if (!MicPicker.savedIsBluetooth(service) || !host.hasBluetoothConnectPermission()) {
                CallLink.release(RecordingMediaService.INTERRUPT_LINK_HOLDER)
            }
        }
        if (keepCallModeWanted()) {
            if (bluetooth &&
                (!CallLink.isHeldBy(RecordingMediaService.CALL_LINK_HOLDER) || CallLink.state == BluetoothMicRoute.State.CLOSED)
            ) {
                CallLink.acquire(service, RecordingMediaService.CALL_LINK_HOLDER, device!!) { ok ->
                    if (!ok) EventLog.error(tag = EventLog.AUDIO, message = "keep call mode: link failed, will retry on next recording")
                }
            } else if (!bluetooth) {
                CallLink.retain(RecordingMediaService.CALL_LINK_HOLDER)
            }
        } else if (callLinkReleaseDelayMs > 0 &&
            CallLink.isHeldBy(RecordingMediaService.CALL_LINK_HOLDER) &&
            CallLink.state != BluetoothMicRoute.State.CLOSED
        ) {
            host.postDelayed({ this.reconcileCallLink() }, callLinkReleaseDelayMs)
        } else {
            CallLink.release(RecordingMediaService.CALL_LINK_HOLDER)
        }
    }

    companion object {
        /** Blue mode: shorter takes are accidental double presses and are not sent. */
        private const val MIN_TAKE_SECONDS = 0.3
    }
}
