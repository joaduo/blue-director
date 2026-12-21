package com.bluesmart.recorder.service

import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BlueReplies
import com.bluesmart.recorder.blue.ChatView
import com.bluesmart.recorder.blue.MediaKeysRoute
import com.bluesmart.recorder.blue.TakeOrigin
import com.bluesmart.recorder.blue.handsFree
import com.bluesmart.recorder.blue.lastView
import com.bluesmart.recorder.blue.mediaAction
import com.bluesmart.recorder.blue.mediaButtons
import com.bluesmart.recorder.blue.mediaKeysRoute
import com.bluesmart.recorder.blue.muted
import com.bluesmart.recorder.log.CommandLog
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.sms.SmsHub
import com.bluesmart.recorder.sms.SmsPrefs
import android.app.Service
import com.bluesmart.recorder.stt.SttHub

/**
 * Media-key dispatch: every control (watch, headset, card buttons) resolves
 * its slot to a persisted [MediaAction] and lands here. Routes to the SMS or
 * blue conversation per [BluePrefs.mediaKeysRoute]; [Host] is the service
 * back-channel for the take pipeline, replies and preferences.
 */
internal class MediaActionRouter(
    private val service: Service,
    private val host: Host,
) {
    interface Host {
        fun peekOrigin(): TakeOrigin?
        fun consumeOrigin(): TakeOrigin
        fun toggleRecording()
        fun stopRecording(reason: StopReason)
        fun stopAndInterrupt()
        fun pauseHandsFree(reason: String)
        fun stopSelf()
        fun post(action: Runnable)
        fun bluePrefs(): BluePrefs
        fun smsPrefs(): SmsPrefs
        fun smsHub(): SmsHub
        fun sttHub(): SttHub
        fun replies(): BlueReplies?
    }

    /**
     * A control arrived: its slot's mapped action runs. Peeked — the action
     * itself consumes the origin for its own start/stop logs. Logged with
     * the sender: on the watch the phone UI is invisible, so the log is the
     * only trace of which control did what.
     */
    fun dispatchMediaSlot(slot: MediaSlot) {
        val origin = host.peekOrigin()
        val action = host.bluePrefs().mediaAction(slot)
        if (action == MediaAction.NONE) {
            CommandLog.add(service, "media key ${slot.key} from ${origin?.packageName ?: TakeOrigin.UNKNOWN}: no action mapped — ignored")
            return
        }
        EventLog.add(tag = EventLog.AUDIO, message = "media key ${slot.key} from ${origin?.packageName ?: TakeOrigin.UNKNOWN} → ${action.name.lowercase()}")
        runMediaAction(action)
    }

    /**
     * Which chat view the media keys drive: [MediaKeysRoute.AUTO] follows
     * the last-opened view ([BluePrefs.lastView]); the other values pin
     * the route manually. The armed flag stays global either way — one
     * headset, one session; only the routing is contextual.
     */
    private fun mediaKeysView(): ChatView = when (host.bluePrefs().mediaKeysRoute) {
        MediaKeysRoute.SMS -> ChatView.SMS
        MediaKeysRoute.CONNECTED -> ChatView.BLUE
        MediaKeysRoute.AUTO -> host.bluePrefs().lastView
    }

    /**
     * Executes the action a media slot resolved to — the central table the
     * remapping reads; every control lands here. [MediaAction.NONE] never
     * reaches (filtered by [dispatchMediaSlot]). Actions with no meaning
     * in the routed-to view are no-ops.
     */
    private fun runMediaAction(action: MediaAction) {
        if (mediaKeysView() == ChatView.SMS) {
            runSmsMediaAction(action)
            return
        }
        val state = ServiceStatus.current
        when (action) {
            // The record button's semantics: an idle tap while a reply runs
            // interrupts it before the take opens.
            MediaAction.TOGGLE_RECORDING -> {
                if (ControlPanel.recordInterrupts(state)) {
                    host.replies()?.stopAndInterrupt()
                }
                host.toggleRecording()
            }
            // Queue behind a running reply: no interrupt — the take's prompt
            // waits in the conversation's server-side queue (the panel's QUEUE slot).
            MediaAction.ENQUEUE_TAKE -> host.toggleRecording()
            MediaAction.CANCEL_OR_QUEUE -> when (ControlPanel.slot(state)) {
                ControlPanel.Slot.CANCEL -> host.stopRecording(StopReason.DISCARD_USER)
                // A plain take either way: behind a running turn its prompt
                // queues; during pure speech the take pauses it and the
                // reply resumes after.
                ControlPanel.Slot.QUEUE, ControlPanel.Slot.RECORD_RESUME -> host.toggleRecording()
                ControlPanel.Slot.NONE -> CommandLog.add(service, "cancelOrQueue ignored: nothing to cancel or queue")
            }
            MediaAction.REPLAY_LAST_RESPONSE -> host.replies()?.repeat()
                ?: CommandLog.add(service, "replayLastResponse ignored: blue mode off")
            MediaAction.CANCEL_CURRENT_TAKE -> {
                if (state.recording) host.stopRecording(StopReason.DISCARD_USER)
                else CommandLog.add(service, "cancelCurrentTake ignored: no take open")
            }
            MediaAction.STOP_SERVICE -> {
                if (state.recording) host.stopRecording(StopReason.DISCARD_USER)
                host.stopSelf()
            }
            MediaAction.INTERRUPT_AGENT -> {
                if (host.replies() == null) CommandLog.add(service, "interruptAgent ignored: blue mode off")
                else host.stopAndInterrupt()
            }
            MediaAction.TOGGLE_HANDS_FREE -> {
                EventLog.add(tag = EventLog.AUDIO, message = "hands-free: ${if (host.bluePrefs().handsFree) "off" else "on"} from a media key")
                host.bluePrefs().handsFree = !host.bluePrefs().handsFree // prefsListener does the rest
            }
            // "Shush" — cut the speech and brake the loop so no owed
            // reopen fires afterwards; the next spoken reply (rearm) or
            // a user take lifts it.
            MediaAction.STOP_SPEAKING -> {
                host.replies()?.stopSpeaking()
                host.pauseHandsFree("stop speaking")
            }
            MediaAction.MUTE -> {
                EventLog.add(tag = EventLog.AUDIO, message = "mute: ${if (host.bluePrefs().muted) "off" else "on"} from a media key")
                host.bluePrefs().muted = !host.bluePrefs().muted // prefsListener does the rest
            }
            // The card only exists while media buttons are on, so this is
            // always "off"; the control panel's headset turns them back on.
            MediaAction.DISMISS_MEDIA_BUTTONS -> dismissMediaButtons("media keys button")
            MediaAction.NONE -> Unit
        }
    }

    /**
     * The SMS route. The record slots run an SMS take on the local
     * [SttHub] — the SMS screen's own engine/languages/source settings.
     * Constraint: the SMS session only exists while the
     * service runs, so SMS media keys need it alive (it already is
     * whenever the media buttons are armed). The foreground SMS screen
     * may still run the take through its own take path (see
     * [SmsHub.toggleTake]) — it then resolves by the take-end rule
     * (field up: the text lands for review; field hidden: it sends);
     * actions with no SMS meaning are no-ops.
     */
    private fun runSmsMediaAction(action: MediaAction) {
        val state = ServiceStatus.current
        when (action) {
            // A press while a take is live finishes it (and it resolves
            // per its own kind); an idle press opens one.
            MediaAction.TOGGLE_RECORDING,
            MediaAction.ENQUEUE_TAKE -> host.smsHub().toggleTake()
            MediaAction.CANCEL_OR_QUEUE,
            MediaAction.CANCEL_CURRENT_TAKE -> {
                if (host.sttHub().state.value.busy) {
                    host.smsHub().cancelTake()
                } else {
                    CommandLog.add(service, "${action.name.lowercase()} ignored (sms): no take open")
                }
            }
            // "Repeat" reads the newest inbound SMS again.
            MediaAction.REPLAY_LAST_RESPONSE -> host.smsHub().replayLastInbound()
            MediaAction.STOP_SERVICE -> {
                if (state.recording) host.stopRecording(StopReason.DISCARD_USER)
                host.smsHub().cancelTake()
                host.stopSelf()
            }
            // The agent's turn is a Blue-side concept — nothing to cut over SMS.
            MediaAction.INTERRUPT_AGENT ->
                CommandLog.add(service, "interruptAgent ignored (sms): no agent turn over SMS")
            // SMS has its own loop: the mic reopens after each reply is read.
            MediaAction.TOGGLE_HANDS_FREE -> {
                EventLog.add(tag = EventLog.AUDIO, message = "sms hands-free: ${if (host.smsPrefs().handsFree) "off" else "on"} from a media key")
                host.smsPrefs().handsFree = !host.smsPrefs().handsFree
            }
            MediaAction.STOP_SPEAKING -> host.smsHub().stopSpeech()
            MediaAction.MUTE -> {
                EventLog.add(tag = EventLog.AUDIO, message = "mute: ${if (host.bluePrefs().muted) "off" else "on"} from a media key")
                host.bluePrefs().muted = !host.bluePrefs().muted // prefsListener does the rest
            }
            // The card only exists while media keys are on, so this is
            // always "off"; the control panel's headset turns them back on.
            MediaAction.DISMISS_MEDIA_BUTTONS -> dismissMediaButtons("media keys button")
            MediaAction.NONE -> Unit
        }
    }

    /**
     * The user swiped the media player away: media buttons off, nothing
     * else. Posted — this can run inside the session's own player callback,
     * and turning the buttons off releases that session.
     */
    fun dismissMediaButtons(why: String) {
        val origin = host.consumeOrigin()
        host.post {
            if (!host.bluePrefs().mediaButtons) return@post
            EventLog.add(tag = EventLog.AUDIO, message = "$why by ${origin.packageName}: media keys off")
            host.bluePrefs().mediaButtons = false // prefsListener releases the session
        }
    }
}
