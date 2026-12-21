package com.bluesmart.recorder.ui.sms

import android.app.Application
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import androidx.compose.ui.text.TextRange
import androidx.compose.ui.text.input.TextFieldValue
import androidx.core.content.ContextCompat
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BottomBarButton
import com.bluesmart.recorder.blue.QuickPanel
import com.bluesmart.recorder.blue.QuickSection
import com.bluesmart.recorder.blue.mediaButtons
import com.bluesmart.recorder.blue.muted
import com.bluesmart.recorder.blue.quickSections
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.service.RecordingMediaService
import com.bluesmart.recorder.service.ServiceStatus
import com.bluesmart.recorder.sms.SmsDir
import com.bluesmart.recorder.sms.SmsEntry
import com.bluesmart.recorder.sms.SmsHeader
import com.bluesmart.recorder.sms.SmsHub
import com.bluesmart.recorder.sms.SmsPrefs
import com.bluesmart.recorder.sms.SmsStatus
import com.bluesmart.recorder.stt.RunPhase
import com.bluesmart.recorder.stt.RunSpec
import com.bluesmart.recorder.stt.SttHub
import com.bluesmart.recorder.stt.SttLiveState
import com.bluesmart.recorder.stt.SttPrefs
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

/** The SMS chat's screen state — the thread itself streams from [SmsHub.messages]. */
data class SmsUiState(
    /** The composer field — selection-aware so takes write at the cursor. */
    val draft: TextFieldValue = TextFieldValue(),
    val serverNumber: String = "",
    val handsFree: Boolean = false,
    /** The app's global mute — speech and earcons off. */
    val muted: Boolean = false,
    /** `__hdr mus=on` — replies painted, not spoken. */
    val musicMode: Boolean = false,
    /** The media-keys session armed — the global flag the Blue bar's toggle edits too. */
    val mediaButtons: Boolean = true,
    /** The service ceded the keys to a music player (its music mode). */
    val serviceMusicMode: Boolean = false,
    /** Quick toggles the SMS bar shows — decoupled from the Blue bar's own set. */
    val bottomButtons: Set<BottomBarButton> = SmsPrefs.DEFAULT_BOTTOM_BUTTONS,
    /** The composer field shown — the "Text prompt" toggle. */
    val textPromptVisible: Boolean = true,
    /** Send was pressed mid-take: the take's finish ships the whole resulting draft. */
    val sendOnTakeEnd: Boolean = false,
    /** When the session dot last sent `ses=off` — 0 while the session was never ended. */
    val sessionEndedAt: Long = 0L,
    val sttPhase: RunPhase = RunPhase.IDLE,
    /**
     * The latest server-side note for the status line — a send result or
     * a quiet reply — or null. Auto-clears; persistent states (mute,
     * music mode, missing number) sit under it in the marquee.
     */
    val statusNote: String? = null,
    /** A reply is queued for or being read by TTS. */
    val speechPending: Boolean = false,
    val speakingMessageId: Long? = null,
    /** Sections pinned into the SMS panel's quick settings; empty hides the gear. */
    val quickSections: Set<QuickSection> = emptySet(),
) {
    val listening: Boolean get() = sttPhase != RunPhase.IDLE

    /** The composer field is on screen: takes stream live text at the cursor. */
    val composerVisible: Boolean get() = textPromptVisible && BottomBarButton.TEXT_ENTRY in bottomButtons

    /** What finishing a live take does — the record button's glyph mirrors it. */
    val takeSendsOnFinish: Boolean get() = sendOnTakeEnd || !composerVisible
}

class SmsViewModel(app: Application) : AndroidViewModel(app) {

    private val context get() = getApplication<Application>()
    val hub = SmsHub.get(app)
    private val sttHub = SttHub.get(app)
    private val prefs = SmsPrefs(app)
    private val sttPrefs = SttPrefs(app)
    private val bluePrefs = BluePrefs(app)
    private val sharedPrefs = context.getSharedPreferences("blue_smart_prefs", Context.MODE_PRIVATE)

    val messages: StateFlow<List<SmsEntry>> = hub.messages

    private val _state = MutableStateFlow(
        SmsUiState(
            serverNumber = prefs.serverNumber,
            handsFree = prefs.handsFree,
            muted = bluePrefs.muted,
            musicMode = prefs.musicMode,
            mediaButtons = bluePrefs.mediaButtons,
            bottomButtons = prefs.bottomButtons,
            textPromptVisible = prefs.textPromptVisible,
            sessionEndedAt = prefs.sessionEndedAt,
            quickSections = bluePrefs.quickSections(QuickPanel.SMS),
        )
    )
    val state: StateFlow<SmsUiState> = _state.asStateFlow()

    private var sttJob: Job? = null

    /** The live take's footprint in the draft, or null (idle, or untracked). */
    private var take: TakeSpan? = null

    /** The X button fired — the finishing run's text must not land anywhere. */
    private var takeCancelled = false

    /** Media keys route a take here while this screen is up — it resolves by the shared take-end rule. */
    private val takeDriver = object : SmsHub.TakeDriver {
        override fun startTake() = this@SmsViewModel.startTake()
        override fun cancelTake() = this@SmsViewModel.cancelTake()
    }

    /** Serial so a stale clearer can't wipe a newer note. */
    private var statusSeq = 0

    private val prefsListener = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
        when {
            key == SmsPrefs.KEY_SERVER_NUMBER -> _state.update { it.copy(serverNumber = prefs.serverNumber) }
            key == SmsPrefs.KEY_MUSIC_MODE -> _state.update { it.copy(musicMode = prefs.musicMode) }
            key == SmsPrefs.KEY_HANDS_FREE -> _state.update { it.copy(handsFree = prefs.handsFree) }
            key == SmsPrefs.KEY_BOTTOM_BUTTONS -> _state.update { it.copy(bottomButtons = prefs.bottomButtons) }
            key == SmsPrefs.KEY_TEXT_PROMPT -> _state.update { it.copy(textPromptVisible = prefs.textPromptVisible) }
            key == SmsPrefs.KEY_SESSION_ENDED_AT -> _state.update { it.copy(sessionEndedAt = prefs.sessionEndedAt) }
            key == BluePrefs.KEY_MUTED -> _state.update { it.copy(muted = bluePrefs.muted) }
            key == BluePrefs.KEY_MEDIA_BUTTONS -> _state.update { it.copy(mediaButtons = bluePrefs.mediaButtons) }
            BluePrefs.isQuickPinKey(key) ->
                _state.update { it.copy(quickSections = bluePrefs.quickSections(QuickPanel.SMS)) }
        }
        // The composer going away mid-take detaches the span: the take
        // finishes untracked and sends on completion.
        if (!_state.value.composerVisible) detachTakeSpan()
    }

    init {
        sharedPrefs.registerOnSharedPreferenceChangeListener(prefsListener)
        hub.takeDriver = takeDriver
        viewModelScope.launch {
            sttHub.state.collect { live ->
                _state.update { it.copy(sttPhase = live.phase) }
                if (live.phase == RunPhase.LISTENING) writeTakeText(liveTakeText(live))
            }
        }
        viewModelScope.launch {
            ServiceStatus.state.map { it.musicMode }.distinctUntilChanged()
                .collect { m -> _state.update { it.copy(serviceMusicMode = m) } }
        }
        viewModelScope.launch { hub.musicMode.collect { m -> _state.update { it.copy(musicMode = m) } } }
        viewModelScope.launch {
            hub.speechPending.collect { p -> _state.update { it.copy(speechPending = p) } }
        }
        viewModelScope.launch {
            hub.speakingMessageId.collect { id -> _state.update { it.copy(speakingMessageId = id) } }
        }
        // Server-side notes for the status line: the last outbound entry's
        // send result and replies that came back quiet. The first emission
        // only seeds the markers — old entries aren't news.
        var seeded = false
        var lastOut: Pair<Long, SmsStatus>? = null
        var lastInId: Long? = null
        viewModelScope.launch {
            hub.messages.collect { list ->
                val out = list.lastOrNull { it.dir == SmsDir.OUT }
                val inbound = list.lastOrNull { it.dir == SmsDir.IN }
                if (seeded) {
                    if (out != null && lastOut != out.id to out.status) {
                        when (out.status) {
                            SmsStatus.SENT -> statusNote("message sent")
                            SmsStatus.FAILED -> statusNote("send failed — tap the bubble to resend")
                            else -> {}
                        }
                    }
                    if (inbound != null && inbound.id != lastInId && SmsHeader.isQuiet(inbound.text)) {
                        statusNote("reply quiet — painted, not spoken")
                    }
                }
                seeded = true
                if (out != null) lastOut = out.id to out.status
                if (inbound != null) lastInId = inbound.id
            }
        }
        // The SMS hands-free loop: once a reply was read, reopen the mic —
        // edge-triggered on speech pending going true→false, suspended
        // while muted or the server reported music mode.
        var wasPending = false
        viewModelScope.launch {
            hub.speechPending.collect { pending ->
                val rearm = wasPending && !pending
                wasPending = pending
                if (rearm && state.value.handsFree && !state.value.muted &&
                    !state.value.musicMode && !state.value.listening && state.value.draft.text.isBlank()
                ) {
                    startTake()
                }
            }
        }
    }

    override fun onCleared() {
        if (hub.takeDriver === takeDriver) hub.takeDriver = null
        sharedPrefs.unregisterOnSharedPreferenceChangeListener(prefsListener)
        sttHub.stop()
        super.onCleared()
    }

    /** The latest server-side note for the marquee, fading after a few seconds. */
    private fun statusNote(text: String) {
        val seq = ++statusSeq
        _state.update { it.copy(statusNote = text) }
        viewModelScope.launch {
            delay(STATUS_NOTE_MS)
            if (statusSeq == seq) _state.update { it.copy(statusNote = null) }
        }
    }

    /**
     * The composer field changed. While a take is live it owns a span:
     * edits outside it apply (the anchor follows), an edit into the span
     * freezes the take — it never writes again.
     */
    fun setDraft(value: TextFieldValue) {
        take?.onUserEdit(_state.value.draft.text, value.text)
        _state.update { it.copy(draft = value) }
    }

    /**
     * The composer's send: the draft goes out as an SMS. Pressed mid-take
     * it reads dictate & send — the take finishes now, its final text
     * lands in the field and the whole resulting draft ships.
     */
    fun send() {
        if (_state.value.listening) {
            _state.update { it.copy(sendOnTakeEnd = true) }
            sttHub.stop()
            return
        }
        sendNow(_state.value.draft.text)
    }

    /** The actual send; [keepDraft] keeps the field's text (eyes-free take sends). */
    private fun sendNow(text: String, keepDraft: Boolean = false) {
        val entry = hub.send(text)
        if (entry == null) {
            statusNote("not sent — see the thread")
            return
        }
        take = null
        if (!keepDraft) _state.update { it.copy(draft = TextFieldValue()) }
    }

    /**
     * The session dot: a header-only `__hdr ses=off` ends the holder's
     * session (the offline close path) and marks it ended — a send
     * after that believes it live again.
     */
    fun endSession() = hub.endSession()

    /** A failed outbound bubble's armed second tap. */
    fun resend(id: Long) = hub.resend(id)

    /** Tap on an inbound bubble: read it (header stripped), or stop it. */
    fun toggleSpeak(id: Long) = hub.toggleSpeak(id)

    fun setHandsFree(on: Boolean) {
        prefs.handsFree = on
        _state.update { it.copy(handsFree = on) }
    }

    fun setMuted(on: Boolean) {
        bluePrefs.muted = on
        hub.onMutedChanged()
        _state.update { it.copy(muted = on) }
    }

    /**
     * The keyboard toggle: the composer field shows or hides. Hiding it
     * mid-take detaches the span — the take finishes untracked and sends
     * on completion.
     */
    fun setTextPromptVisible(on: Boolean) {
        prefs.textPromptVisible = on
        _state.update { it.copy(textPromptVisible = on) }
        if (!on) detachTakeSpan()
    }

    /**
     * The media-keys toggle — the same global armed flag the Blue bar
     * edits: one headset, one session; only the routing is contextual.
     */
    fun setMediaButtons(on: Boolean) {
        // Music mode holds the session released: "on" is then the local
        // way back to conversation — the service interrupts it itself.
        if (on && ServiceStatus.current.musicMode) {
            sendToService(RecordingMediaService.ACTION_MEDIA_BUTTONS_ON)
            return
        }
        bluePrefs.mediaButtons = on
        _state.update { it.copy(mediaButtons = on) }
    }

    private fun sendToService(action: String) {
        try {
            ContextCompat.startForegroundService(
                context,
                Intent(context, RecordingMediaService::class.java).setAction(action),
            )
        } catch (e: Exception) {
            EventLog.error("could not reach the service: ${e.message}")
        }
    }

    /**
     * The mic button: a take starts the configured STT engine's live
     * session (a reply in flight is cut first, like blue's interrupt) and
     * its partials stream into the composer at the cursor — while it is
     * up, where finishing always lands the text for review (hands-free
     * included). No field means "no text prompt": the text sends straight
     * away when it lands — the only send-on-finish stop.
     */
    fun toggleRecording() {
        if (_state.value.listening) {
            sttHub.stop()
            return
        }
        startTake()
    }

    /**
     * The X button: aborts the live take and lifts its span out of the
     * draft — partial text goes away with it. A frozen span is the user's
     * own text by then and stays.
     */
    fun cancelTake() {
        takeCancelled = true
        _state.update { it.copy(sendOnTakeEnd = false) }
        // A hub-run direct take in flight drops the same way.
        hub.markDirectTakeCancelled()
        val t = take
        if (t != null && !t.frozen) removeTakeSpan(t)
        sttHub.stop()
    }

    /**
     * The composer went away mid-take: the span leaves the draft and the
     * take finishes untracked — its text sends on completion.
     */
    private fun detachTakeSpan() {
        val t = take ?: return
        if (!t.frozen && !t.cancelled) removeTakeSpan(t)
        take = null
    }

    private fun startTake() {
        val kind = prefs.sttEngine
        val languages = sttPrefs.languages(kind).ifEmpty { listOf(SmsPrefs.defaultLanguage(kind)) }
        hub.stopSpeech()
        sttJob?.cancel()
        takeCancelled = false
        // A queued send belongs to the take it was pressed on — a fresh
        // take starts clean (also clears a flag a hub-run direct take
        // couldn't consume).
        _state.update { it.copy(sendOnTakeEnd = false) }
        // A take only writes into a composer the user can see.
        take = TakeSpan.open(
            _state.value.draft.text,
            _state.value.draft.selection.start,
            trackDraft = _state.value.composerVisible,
        )
        sttJob = viewModelScope.launch {
            val attempts = sttHub.run(
                RunSpec(kind, sttPrefs.source(kind), languages, sttPrefs.options(kind))
            )
            val span = take
            take = null
            val cancelled = takeCancelled
            takeCancelled = false
            // A send queued mid-take is consumed whatever the outcome.
            val sendFlag = _state.value.sendOnTakeEnd
            if (sendFlag) _state.update { it.copy(sendOnTakeEnd = false) }
            val attempt = attempts.firstOrNull()
            val text = attempt?.text?.trim().orEmpty()
            if (text.isEmpty()) {
                attempt?.error?.let { EventLog.error("sms: stt ${it.code} ${it.message.orEmpty()}") }
                if (span != null && !span.cancelled && !span.frozen) removeTakeSpan(span)
                if (sendFlag) sendNow(_state.value.draft.text)
                return@launch
            }
            if (cancelled) return@launch
            when (resolveTakeEnd(sendFlag, _state.value.composerVisible)) {
                TakeEnd.INSERT -> {
                    if (span != null && !span.frozen) {
                        _state.update { s ->
                            val (newText, cursor) = span.write(s.draft.text, text)
                            s.copy(draft = s.draft.copy(text = newText, selection = TextRange(cursor)))
                        }
                    } else if (span == null) {
                        // The field only became visible mid-take: the take
                        // owns no span — land the text at the draft's end.
                        _state.update {
                            val body = if (it.draft.text.isBlank()) text else it.draft.text + " " + text
                            it.copy(draft = it.draft.copy(text = body, selection = TextRange(body.length)))
                        }
                    }
                    // A frozen span is the user's own text by then — the
                    // take's final text is dropped, like an edit claimed
                    // that ground.
                }
                TakeEnd.SEND_DRAFT -> {
                    // Dictate & send: the final text lands in the field,
                    // then the whole resulting draft ships and it clears.
                    sendNow(mergedDraft(span, text))
                }
                TakeEnd.SEND_TAKE -> {
                    // No field to land in (true eyes-free): only the
                    // take's text goes out; the draft keeps the user's
                    // own text.
                    if (span != null && !span.frozen && !span.cancelled) removeTakeSpan(span)
                    sendNow(text, keepDraft = true)
                }
            }
        }
    }

    /** The draft with the take's final text landed — through its span, or appended. */
    private fun mergedDraft(span: TakeSpan?, text: String): String {
        val draft = _state.value.draft.text
        return if (span != null && !span.frozen && !span.cancelled) {
            span.write(draft, text).first
        } else {
            if (draft.isBlank()) text else "$draft $text"
        }
    }

    /** Streams the take's live text into its draft span (partials + committed segments). */
    private fun writeTakeText(body: String) {
        val t = take ?: return
        if (t.frozen || t.cancelled) return
        _state.update { s ->
            val (newText, cursor) = t.write(s.draft.text, body)
            s.copy(draft = s.draft.copy(text = newText, selection = TextRange(cursor)))
        }
    }

    /** Lifts the take's span out of the draft, cursor at the seam. */
    private fun removeTakeSpan(t: TakeSpan) {
        _state.update { s ->
            val (newText, cursor) = t.remove(s.draft.text)
            s.copy(draft = s.draft.copy(text = newText, selection = TextRange(cursor)))
        }
    }

    /** The take's text so far: committed segments plus the in-flight partial. */
    private fun liveTakeText(live: SttLiveState): String =
        (live.segments.mapNotNull {
            it.alternatives.firstOrNull()?.text?.trim()?.takeIf(String::isNotEmpty)
        } + listOfNotNull(live.partial.trim().takeIf(String::isNotEmpty)))
            .joinToString(" ")

    companion object {
        private const val STATUS_NOTE_MS = 8_000L
    }
}
