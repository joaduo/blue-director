package com.bluesmart.recorder.sms

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.telephony.PhoneNumberUtils
import androidx.core.content.ContextCompat
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.ReplySpeaker
import com.bluesmart.recorder.blue.SpeechText
import com.bluesmart.recorder.blue.muted
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.stt.RunSpec
import com.bluesmart.recorder.stt.SttHub
import com.bluesmart.recorder.stt.SttPrefs
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import java.io.File
import java.util.Locale

/**
 * The process-wide SMS coordinator: the persisted single thread, the
 * outbound `__hdr` emission and the inbound filter + header application.
 * A broadcast receiver can reach it with the UI down — the store and the
 * spoken path do not need a screen.
 *
 * v1 is a single dumb thread: no conversation map, no prefixes — the SMS
 * client tracks the active conversation server-side.
 */
class SmsHub private constructor(context: Context) {

    private val appContext = context.applicationContext
    private val prefs = SmsPrefs(appContext)
    private val bluePrefs = BluePrefs(appContext)
    private val store = SmsStore(File(appContext.filesDir, SmsStore.FILE_NAME))
    private val codec: SmsCodec = IdentityCodec
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)

    val messages: StateFlow<List<SmsEntry>> = store.entries

    /** Entries that crossed the air while the SMS screen was not open. */
    private val _unread = MutableStateFlow(0)
    val unread: StateFlow<Int> = _unread.asStateFlow()

    /** The latest `__hdr mus=…` from the server — replies painted, not spoken. */
    private val _musicMode = MutableStateFlow(prefs.musicMode)
    val musicMode: StateFlow<Boolean> = _musicMode.asStateFlow()

    /** TTS state, mirrored from the lazily created speaker. */
    private val _speechPending = MutableStateFlow(false)
    val speechPending: StateFlow<Boolean> = _speechPending.asStateFlow()
    private val _speakingMessageId = MutableStateFlow<Long?>(null)
    val speakingMessageId: StateFlow<Long?> = _speakingMessageId.asStateFlow()

    /** True while the SMS screen is on screen: nothing counts as unread then. */
    @Volatile
    var viewing = false

    /** entryId → send results still expected (multipart sends). */
    private val pendingParts = HashMap<Long, Int>()

    /** entryId → header fields that entry carried (re-dirtied when the send fails). */
    private val sentFields = HashMap<Long, Set<String>>()

    private var speaker: ReplySpeaker? = null

    private fun speaker(): ReplySpeaker = speaker ?: ReplySpeaker(appContext, scope).also { sp ->
        speaker = sp
        sp.muted = bluePrefs.muted
        sp.musicMode = _musicMode.value
        scope.launch { sp.pending.collect { _speechPending.value = it } }
        scope.launch { sp.speakingMessageId.collect { _speakingMessageId.value = it } }
    }

    fun markRead() {
        _unread.value = 0
    }

    fun clearHistory() {
        store.clear()
        _unread.value = 0
    }

    // -- outbound -----------------------------------------------------

    /**
     * Sends [text] to the server phone. An empty thread means the
     * session's first message: the header then carries every sendable
     * config value; afterwards only changed (dirty) ones ride — plus
     * `v=` whenever it differs from the default, so a client restart
     * cannot silently reset it. [extraFields] are one-shot header
     * fields for this send only (e.g. `ses=off`) — a header-only
     * message (empty [text]) is pure control and still crosses.
     * Returns the thread entry, null when the send was refused outright
     * (no server number, no permission, empty text with no control).
     */
    fun send(text: String, extraFields: Map<String, String> = emptyMap()): SmsEntry? {
        val body = text.trim()
        // A bare empty send stays refused; an explicit control field
        // makes it a legitimate header-only message.
        if (body.isEmpty() && extraFields.isEmpty()) return null
        val dest = prefs.serverNumber
        if (dest.isBlank()) {
            notice("Set the server phone number in the SMS settings first")
            return null
        }
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.SEND_SMS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            notice("SMS permission not granted")
            return null
        }
        val firstSession = store.entries.value.none { it.dir != SmsDir.NOTICE }
        val fields = LinkedHashMap(outgoingFields(firstSession))
        fields.putAll(extraFields)
        val header = SmsHeader.format(fields)
        val clear = if (header.isEmpty()) body else if (body.isEmpty()) header else "$header\n$body"
        // The codec seam: what goes on the air — and into the raw view — is the
        // encoded form (identity today; a future envelope produces text-safe bytes).
        val wire = codec.encode(clear.toByteArray(Charsets.UTF_8)).toString(Charsets.UTF_8)
        val entry = store.append(SmsDir.OUT, wire, System.currentTimeMillis(), SmsStatus.PENDING)
        // One-shot fields are not config: a failed send must not leave
        // them dirty to ride a later message.
        sentFields[entry.id] = fields.keys - extraFields.keys
        try {
            SmsGateway.send(appContext, entry.id, dest, wire, selectedSubscription())
            prefs.clearDirty(fields.keys)
            EventLog.add("sms: out ${wire.length} chars to $dest")
        } catch (e: Exception) {
            markFailed(entry.id, "send failed: ${e.message}")
        }
        return entry
    }

    /**
     * The session dot's tap: a header-only `__hdr ses=off` — the holder's
     * offline close path — then the marker that turns the dot gray.
     * Refused sends (no server number) mark nothing; a send after the
     * marker believes the session live again.
     */
    fun endSession() {
        val entry = send("", extraFields = mapOf("ses" to "off")) ?: return
        // `entry.at`, not now: the ses=off send itself never reads as
        // activity after the marker.
        prefs.sessionEndedAt = entry.at
    }

    /** The picked SIM while it is still an active subscription; anything else sends on the default. */
    private fun selectedSubscription(): Int {
        val active = SmsSim.activeSubscriptions(appContext).map { it.subscriptionId }
        return SmsSim.resolve(prefs.subscriptionId, active)
    }

    /** Header fields for the next outbound SMS — first session dumps everything sendable. */
    fun outgoingFields(firstSession: Boolean): Map<String, String> {
        val fields = LinkedHashMap<String, String>()
        val verbosity = prefs.verbosity
        if (firstSession || "v" in prefs.dirtyFields() || verbosity != SmsPrefs.VERBOSITY_LAST) {
            fields["v"] = verbosity
        }
        return fields
    }

    // -- media-key takes --------------------------------------------------

    /**
     * The foreground screen's take driver — the SMS chat registers one
     * while its view model lives. A media-key take prefers it (the
     * live-insert field UX applies); without an observer the take runs
     * directly here.
     */
    @Volatile
    var takeDriver: TakeDriver? = null

    private val sttHub by lazy { SttHub.get(appContext) }
    private val sttPrefs by lazy { SttPrefs(appContext) }

    /** The direct take (no screen up); finishing sends the text straight away. */
    private var mediaTake: Job? = null
    @Volatile private var mediaTakeCancelled = false

    /**
     * Eyes-free record toggle — media keys: a live take finishes (and
     * resolves per its own kind); an idle press opens one — through the
     * foreground screen while it is up, directly here otherwise.
     */
    fun toggleTake() {
        if (sttHub.state.value.busy) {
            sttHub.stop()
            return
        }
        takeDriver?.takeIf { viewing }?.let { it.startTake(); return }
        startDirectTake()
    }

    /** Media-key cancel: the live take is aborted — nothing is sent. */
    fun cancelTake() {
        mediaTakeCancelled = true
        takeDriver?.cancelTake() ?: sttHub.stop()
    }

    /** A screen-side cancel also drops a direct take still in flight. */
    fun markDirectTakeCancelled() {
        mediaTakeCancelled = true
    }

    /** The media-key "repeat": the newest inbound SMS is read again. */
    fun replayLastInbound() {
        val entry = store.entries.value.lastOrNull { it.dir == SmsDir.IN } ?: return
        toggleSpeak(entry.id)
    }

    /**
     * A media-key take with no screen up: transcribes on the SMS screen's
     * own STT settings and sends the text — never a field insert;
     * eyes-free always means send-on-finish.
     */
    private fun startDirectTake() {
        val kind = prefs.sttEngine
        val languages = sttPrefs.languages(kind).ifEmpty { listOf(SmsPrefs.defaultLanguage(kind)) }
        stopSpeech()
        mediaTakeCancelled = false
        mediaTake = scope.launch {
            val attempts = sttHub.run(
                RunSpec(kind, sttPrefs.source(kind), languages, sttPrefs.options(kind))
            )
            mediaTake = null
            val cancelled = mediaTakeCancelled
            mediaTakeCancelled = false
            val attempt = attempts.firstOrNull() ?: return@launch
            val text = attempt.text.trim()
            if (text.isEmpty()) {
                attempt.error?.let { EventLog.error("sms: stt ${it.code} ${it.message.orEmpty()}") }
                return@launch
            }
            if (!cancelled) send(text)
        }
    }

    /** One part's send result from [SmsSentReceiver] (or the test transport seam). */
    fun onSentResult(entryId: Long, ok: Boolean, error: String?, parts: Int) {
        if (ok) {
            val left = (pendingParts[entryId] ?: parts) - 1
            if (left > 0) {
                pendingParts[entryId] = left
                return
            }
            pendingParts.remove(entryId)
            sentFields.remove(entryId)
            store.update(entryId) { it.copy(status = SmsStatus.SENT) }
            EventLog.add("sms: sent #$entryId")
        } else {
            markFailed(entryId, error ?: "send failed")
        }
    }

    private fun markFailed(entryId: Long, error: String) {
        pendingParts.remove(entryId)
        sentFields.remove(entryId)?.forEach(prefs::markDirty)
        store.update(entryId) { it.copy(status = SmsStatus.FAILED) }
        EventLog.error("sms: #$entryId $error")
    }

    /** Resends a failed outbound entry as a new message. */
    fun resend(id: Long) {
        val entry = store.entries.value.firstOrNull { it.id == id } ?: return
        if (entry.dir != SmsDir.OUT || entry.status != SmsStatus.FAILED) return
        // The stored text is the wire body — the resend's config header
        // is rebuilt from the current config (`v=`); the one-shot control
        // fields the original carried (ses=off) re-ride so the intent
        // lands on retry.
        val (fields, payload) = SmsHeader.parse(entry.text)
        send(payload, extraFields = fields - "v")
    }

    // -- inbound ------------------------------------------------------

    /**
     * A complete inbound SMS (reassembled). Only the configured server
     * number is let through: the thread appends the RAW body — `__hdr`
     * included — then the header is applied (fields meant for the phone)
     * and the payload is spoken with it stripped.
     */
    fun onIncomingSms(sender: String, body: String, ts: Long) {
        val server = prefs.serverNumber
        if (server.isBlank() || !numbersMatch(sender, server)) {
            EventLog.debug("sms: inbound from $sender ignored (not the server number)")
            return
        }
        val text = codec.decode(body.toByteArray(Charsets.UTF_8)).toString(Charsets.UTF_8)
        val entry = store.append(SmsDir.IN, text, ts)
        if (!viewing) _unread.update { it + 1 }
        val (fields, payload) = SmsHeader.parse(text)
        applyFields(fields)
        val spoken = SpeechText.clean(payload)
        if (spoken.isNotBlank() && !SmsHeader.isQuiet(text)) {
            speakReply(entry.id, fields, payload, spoken)
        }
    }

    /** Header fields meant for the phone; the client's own fields never reach us. */
    private fun applyFields(fields: Map<String, String>) {
        for ((key, value) in fields) {
            when (key) {
                "mus" -> {
                    val on = value == "on"
                    _musicMode.value = on
                    prefs.musicMode = on
                    speaker?.musicMode = on
                    EventLog.add("sms: music mode ${if (on) "on" else "off"}")
                }
                // Consumed per-message by replyLang — not a persisted field.
                "lng" -> Unit
                else -> EventLog.debug("sms: hdr field $key=$value ignored (not for the phone)")
            }
        }
    }

    /** The live settings resolved by the companion's [replyLang]. */
    private fun replyLang(fields: Map<String, String>, detected: String?): String? = replyLang(
        fields,
        detected,
        prefs.ttsLanguage,
        sttPrefs.languages(prefs.sttEngine),
        SmsPrefs.defaultLanguage(prefs.sttEngine),
    )

    /** The loose sender match: `PhoneNumberUtils` plus a digit-suffix fallback. */
    private fun numbersMatch(a: String, b: String): Boolean {
        @Suppress("DEPRECATION")
        if (PhoneNumberUtils.compare(a, b)) return true
        val da = a.filter(Char::isDigit)
        val db = b.filter(Char::isDigit)
        return da.isNotEmpty() && db.isNotEmpty() && (da.endsWith(db) || db.endsWith(da))
    }

    // -- speech -------------------------------------------------------

    /**
     * Inbound reads serialize through this lane: language detection is
     * async, and chaining each message's job on the last keeps replies
     * speaking in wire order even when one detects slower than the next.
     */
    private var speakLane: Job? = null

    /**
     * Detect [payload]'s language on-device (the `__hdr` line never
     * reaches the detector), resolve it through [replyLang] and queue
     * [spoken] — the cleaned form — for speech. Replays re-detect:
     * cheap and stateless, no lang column in [SmsStore].
     */
    private fun speakReply(entryId: Long, fields: Map<String, String>, payload: String, spoken: String) {
        val prev = speakLane
        speakLane = scope.launch {
            prev?.join()
            val lang = replyLang(fields, SmsLangDetect.detect(payload))
            speaker().reply(spoken, entryId, lang = lang)
        }
    }

    /** Tap on an inbound bubble: read it, or stop it when it's the one being read. */
    fun toggleSpeak(id: Long) {
        if (_speakingMessageId.value == id) {
            speaker?.stopAll()
            return
        }
        val entry = store.entries.value.firstOrNull { it.id == id && it.dir == SmsDir.IN } ?: return
        val (fields, payload) = SmsHeader.parse(entry.text)
        val spoken = SpeechText.clean(payload)
        if (spoken.isNotBlank()) speakReply(id, fields, payload, spoken)
    }

    /** The record button cutting in: drop whatever is queued or in flight. */
    fun stopSpeech() {
        speaker?.stopAll()
    }

    /** The global mute moved — mirror it into the speaker (created or not). */
    fun onMutedChanged() {
        speaker?.muted = bluePrefs.muted
    }

    private fun notice(text: String) {
        store.append(SmsDir.NOTICE, text, System.currentTimeMillis())
    }

    /**
     * A foreground chat screen driving media-key takes through its own
     * take path. The routed take resolves by the screen's take-end rule —
     * the composer up means the text lands for review, hidden means it
     * sends on finish; with no screen the direct take always sends.
     */
    interface TakeDriver {
        /** Start a take — it resolves by the screen's take-end rule. */
        fun startTake()

        /** Abort the live take. */
        fun cancelTake()
    }

    companion object {
        @Volatile
        private var instance: SmsHub? = null

        fun get(context: Context): SmsHub =
            instance ?: synchronized(this) { instance ?: SmsHub(context).also { instance = it } }

        /**
         * The language an inbound reply is spoken in: the wire `__hdr lng=`
         * when the server sent one, else the language detected on-device
         * (the SMS-mode twin of connected mode's server `lang`), else the
         * settings' speech-language pick, else the take's first configured
         * language — the agent answers in the language it is spoken to.
         * Normalized to ISO 639-1 (`es-AR` → `es`): per-language voice
         * picks key on it.
         */
        internal fun replyLang(
            fields: Map<String, String>,
            detected: String?,
            ttsLanguage: String,
            sttLanguages: List<String>,
            defaultTag: String,
        ): String? {
            val tag = fields["lng"]
                ?: detected
                ?: ttsLanguage.ifBlank { null }
                ?: sttLanguages.firstOrNull()
                ?: defaultTag
            return Locale.forLanguageTag(tag).language.takeIf { it.isNotBlank() }
        }
    }
}
