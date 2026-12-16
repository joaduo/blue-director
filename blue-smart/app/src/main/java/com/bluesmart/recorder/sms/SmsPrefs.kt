package com.bluesmart.recorder.sms

import android.content.Context
import android.content.SharedPreferences
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BottomBarButton
import com.bluesmart.recorder.stt.EngineKind
import java.util.Locale

/** Persisted settings of the SMS screen (same prefs file as the rest of the app). */
class SmsPrefs private constructor(private val prefs: SharedPreferences) {

    constructor(context: Context) : this(
        context.applicationContext.getSharedPreferences("blue_smart_prefs", Context.MODE_PRIVATE)
    )

    /** The server phone's number (the Blue SMS Android handset next to the director). */
    var serverNumber: String
        get() = prefs.getString(KEY_SERVER_NUMBER, null).orEmpty()
        set(value) = prefs.edit().putString(KEY_SERVER_NUMBER, value.trim()).apply()

    /**
     * How many of a turn's spoken replies cross the air: "last" (default,
     * only the turn's last message) or "all". Travels as `__hdr v=…`.
     */
    var verbosity: String
        get() = prefs.getString(KEY_VERBOSITY, VERBOSITY_LAST)?.takeIf { it in VERBOSITIES }
            ?: VERBOSITY_LAST
        set(value) = prefs.edit().putString(KEY_VERBOSITY, value).apply()

    /** The SMS loop: the mic reopens by itself after each reply is read. */
    var handsFree: Boolean
        get() = prefs.getBoolean(KEY_HANDS_FREE, false)
        set(value) = prefs.edit().putBoolean(KEY_HANDS_FREE, value).apply()

    /**
     * Music mode as the server last reported it (`__hdr mus=…`): replies
     * are painted, not spoken. Persisted so a restart cannot leak speech
     * the server already muted.
     */
    var musicMode: Boolean
        get() = prefs.getBoolean(KEY_MUSIC_MODE, false)
        set(value) = prefs.edit().putBoolean(KEY_MUSIC_MODE, value).apply()

    /**
     * Subscription (SIM) outbound SMS leaves on;
     * [SmsSim.DEFAULT_SUBSCRIPTION_ID] = the platform default. A picked
     * SIM that disappears resolves back to the default at send time, so
     * a stale value in here is harmless.
     */
    var subscriptionId: Int
        get() = prefs.getInt(KEY_SUBSCRIPTION_ID, SmsSim.DEFAULT_SUBSCRIPTION_ID)
        set(value) = prefs.edit().putInt(KEY_SUBSCRIPTION_ID, value).apply()

    /**
     * STT engine the record button runs; defaults to the on-device
     * recognizer — SMS mode exists for when there is no data connection.
     */
    var sttEngine: EngineKind
        get() = EngineKind.fromId(prefs.getString(KEY_STT_ENGINE, null).orEmpty())
            ?: EngineKind.ANDROID_ON_DEVICE
        set(value) = prefs.edit().putString(KEY_STT_ENGINE, value.id).apply()

    /**
     * ISO 639-1 code inbound replies are read aloud in — "" = Auto: the
     * wire `__hdr lng=` field or the take's language decides. Phone-local
     * config: it never rides the `__hdr` line.
     */
    var ttsLanguage: String
        get() = prefs.getString(KEY_TTS_LANGUAGE, null).orEmpty()
        set(value) = prefs.edit().putString(KEY_TTS_LANGUAGE, value.trim().lowercase()).apply()

    /**
     * Quick toggles the SMS bottom row shows — the same [BottomBarButton]
     * set the connected bar picks from, stored independently of
     * [BluePrefs.bottomButtons]: the two bars are decoupled in
     * configuration.
     */
    var bottomButtons: Set<BottomBarButton>
        get() = prefs.getStringSet(KEY_BOTTOM_BUTTONS, null)
            ?.let(BluePrefs::parseBottomButtons)
            ?: DEFAULT_BOTTOM_BUTTONS
        set(value) = prefs.edit().putStringSet(KEY_BOTTOM_BUTTONS, value.map { it.name }.toSet()).apply()

    /**
     * The composer field shown — the SMS bar's "Text prompt" toggle.
     * Default on: today's always-visible composer.
     */
    var textPromptVisible: Boolean
        get() = prefs.getBoolean(KEY_TEXT_PROMPT, true)
        set(value) = prefs.edit().putBoolean(KEY_TEXT_PROMPT, value).apply()

    /**
     * When the session dot last ended the session (`__hdr ses=off`) —
     * 0 = never. The top bar believes the session live while a sent
     * outbound is newer than this marker and inside the idle window.
     */
    var sessionEndedAt: Long
        get() = prefs.getLong(KEY_SESSION_ENDED_AT, 0L)
        set(value) = prefs.edit().putLong(KEY_SESSION_ENDED_AT, value).apply()

    /**
     * Header fields that must ride the next outbound SMS — set when a
     * sendable config value changes, cleared when a send carrying them is
     * accepted on the air, re-marked when the send fails.
     */
    fun dirtyFields(): Set<String> =
        prefs.getStringSet(KEY_DIRTY_FIELDS, null).orEmpty()

    fun markDirty(field: String) {
        prefs.edit().putStringSet(KEY_DIRTY_FIELDS, dirtyFields() + field).apply()
    }

    fun clearDirty(fields: Set<String>) {
        val left = dirtyFields() - fields
        if (left.isEmpty()) prefs.edit().remove(KEY_DIRTY_FIELDS).apply()
        else prefs.edit().putStringSet(KEY_DIRTY_FIELDS, left).apply()
    }

    companion object {
        const val VERBOSITY_LAST = "last"
        const val VERBOSITY_ALL = "all"
        val VERBOSITIES = listOf(VERBOSITY_LAST, VERBOSITY_ALL)

        const val KEY_SERVER_NUMBER = "sms_server_number"
        const val KEY_VERBOSITY = "sms_verbosity"
        const val KEY_HANDS_FREE = "sms_hands_free"
        const val KEY_MUSIC_MODE = "sms_music_mode"
        const val KEY_SUBSCRIPTION_ID = "sms_subscription_id"
        const val KEY_STT_ENGINE = "sms_stt_engine"
        const val KEY_TTS_LANGUAGE = "sms_tts_language"
        const val KEY_DIRTY_FIELDS = "sms_dirty_fields"
        const val KEY_BOTTOM_BUTTONS = "sms_bottom_buttons"
        const val KEY_TEXT_PROMPT = "sms_text_prompt"
        const val KEY_SESSION_ENDED_AT = "sms_session_ended_at"

        /** Fresh installs show every SMS-applicable toggle — the SMS bar's full set. */
        val DEFAULT_BOTTOM_BUTTONS: Set<BottomBarButton> = setOf(
            BottomBarButton.SETTINGS_GEAR,
            BottomBarButton.HANDS_FREE,
            BottomBarButton.TEXT_ENTRY,
            BottomBarButton.MEDIA_BUTTONS,
            BottomBarButton.MUTE,
        )

        /** The take's default language tag — ML Kit needs a real tag; the rest take the locale's. */
        fun defaultLanguage(kind: EngineKind): String =
            if (kind == EngineKind.MLKIT) "en-US" else Locale.getDefault().toLanguageTag()

        /** A prefs view over an arbitrary [SharedPreferences] — the unit tests' seam. */
        internal fun of(prefs: SharedPreferences) = SmsPrefs(prefs)
    }
}
