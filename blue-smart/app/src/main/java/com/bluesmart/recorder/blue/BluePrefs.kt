package com.bluesmart.recorder.blue

import android.content.Context
import android.content.SharedPreferences
import com.bluesmart.recorder.audio.DuckStrength
import com.bluesmart.recorder.audio.MusicDuckMode
import com.bluesmart.recorder.service.ServiceMode

enum class BlueCodec(val label: String) {
    OPUS("Opus / OGG"),
    WAV("WAV (PCM 16-bit)"),
}

/** The settings surfaces whose sections can pin into the views' quick settings. */
enum class QuickScreen { AUDIO, VOICE, CONNECTION, SMS, LOG }

/** Which view's quick settings a pin flag feeds — the Blue chat's panel or the SMS thread's. */
enum class QuickPanel { BLUE, SMS }

/**
 * Every pinnable section of every settings screen, in the quick settings
 * panel's fixed order. [prefKey] persists whether the section mirrors into
 * the Blue view's panel and [smsPrefKey] the SMS view's — two independent
 * flags over the same shared settings; [quickDefault] is both flags until
 * the user touches them.
 */
enum class QuickSection(val screen: QuickScreen, val title: String, key: String, val quickDefault: Boolean) {
    BOTTOM_BAR(QuickScreen.AUDIO, "Bottom bar", "bottom_bar", true),
    MICROPHONE(QuickScreen.AUDIO, "Microphone", "microphone", false),
    TAKES(QuickScreen.AUDIO, "Takes", "takes", true),
    DETECTION(QuickScreen.AUDIO, "Voice detection", "detection", true),
    DUCKING(QuickScreen.AUDIO, "Music ducking", "ducking", false),
    AUDIO_EVENTS(QuickScreen.AUDIO, "Audio events", "audio_events", false),
    REPLIES(QuickScreen.VOICE, "Replies", "replies", false),
    VOICE(QuickScreen.VOICE, "Voice", "voice", false),
    PLAYBACK(QuickScreen.VOICE, "Playback", "playback", false),
    ENVIRONMENT(QuickScreen.CONNECTION, "Environment", "environment", true),
    CREDENTIALS(QuickScreen.CONNECTION, "Credentials", "credentials", false),
    SMS(QuickScreen.SMS, "SMS", "sms", true),
    SMS_BOTTOM_BAR(QuickScreen.SMS, "Bottom bar", "sms_bottom_bar", true),
    STT(QuickScreen.SMS, "Speech to text", "stt", false),
    LOG(QuickScreen.LOG, "Log", "log", false),
    ;

    val prefKey: String = BluePrefs.KEY_QUICK_PREFIX + key
    val smsPrefKey: String = BluePrefs.KEY_QUICK_SMS_PREFIX + key

    /** The flag's key for [panel]. */
    fun pinKey(panel: QuickPanel): String = if (panel == QuickPanel.SMS) smsPrefKey else prefKey

    companion object {
        /** The sections of [screen], in panel order. */
        fun of(screen: QuickScreen): List<QuickSection> = entries.filter { it.screen == screen }
    }
}

/**
 * Quick toggles a chat screen's bottom row can show; the record button
 * always stays. Entries list in the connected bar's left-to-right order —
 * its settings section reads top-to-bottom the same way.
 */
enum class BottomBarButton(val label: String) {
    /** Opens quick settings while at least one section is pinned into it. */
    SETTINGS_GEAR("Settings gear"),
    MEDIA_BUTTONS("Media keys"),
    HANDS_FREE("Hands-free"),
    /** Opens an input row to type or paste a prompt instead of speaking it. */
    TEXT_ENTRY("Text prompt"),
    /** Silences every sound of the app; takes keep recording and sending. */
    MUTE("Mute"),
    ;

    companion object {
        /** The SMS bar's left-to-right order — its settings list mirrors it top-to-bottom. */
        val SMS_ORDER: List<BottomBarButton> = listOf(SETTINGS_GEAR, HANDS_FREE, TEXT_ENTRY, MEDIA_BUTTONS, MUTE)
    }
}

/**
 * Which chat view the media keys drive: [AUTO] follows the last-opened
 * view ([BluePrefs.lastView]); [SMS]/[CONNECTED] pin the route manually.
 */
enum class MediaKeysRoute(val label: String) {
    AUTO("Follow the last-opened view"),
    SMS("SMS chat"),
    CONNECTED("Blue chat"),
}

/** The two chat views — the [BluePrefs.lastView] values a media-keys AUTO route resolves to. */
enum class ChatView { BLUE, SMS }

/** One ducking criterion: the mode plus its own knob. */
data class DuckSettings(
    val mode: MusicDuckMode,
    val strength: DuckStrength,
)

/**
 * Persisted settings of the blue screen (same prefs file as the other
 * screens). The class itself holds migrations plus install/service
 * state; the domain surfaces are extension files — [BluePrefsEnv]
 * (server URL, auth, focus, dispatch), [BluePrefsSpeech] (takes,
 * speech, ducking, voice thresholds), [BluePrefsUi] (quick settings,
 * bottom bar, media keys).
 */
class BluePrefs private constructor(internal val prefs: SharedPreferences) {

    constructor(context: Context) : this(
        context.applicationContext.getSharedPreferences("blue_smart_prefs", Context.MODE_PRIVATE)
    )

    init {
        // Retired settings — the earlier host + port lookup, and the hands-free
        // VAD switch, no-speech window and auto-pause count; nothing reads them.
        val stale = prefs.all.keys.filter { it.startsWith("blue_port|") || it in STALE_KEYS }
        if (stale.isNotEmpty()) prefs.edit().apply { stale.forEach(::remove) }.apply()
        // The gear panel became quick settings: carry the old flags over once.
        val legacy = prefs.all.filterKeys { it.startsWith(LEGACY_GEAR_PREFIX) }
        if (legacy.isNotEmpty()) {
            prefs.edit().apply {
                legacy.forEach { (key, value) ->
                    val quickKey = KEY_QUICK_PREFIX + key.removePrefix(LEGACY_GEAR_PREFIX)
                    if (value is Boolean && !prefs.contains(quickKey)) putBoolean(quickKey, value)
                    remove(key)
                }
            }.apply()
        }
        // The Server section is now Credentials: carry its pin flag over once.
        val serverPin = prefs.all[KEY_QUICK_PREFIX + "server"]
        if (serverPin is Boolean) {
            prefs.edit().apply {
                if (!prefs.contains(QuickSection.CREDENTIALS.prefKey)) {
                    putBoolean(QuickSection.CREDENTIALS.prefKey, serverPin)
                }
                remove(KEY_QUICK_PREFIX + "server")
            }.apply()
        }
        // The pin flags split per panel: the SMS flags seed once from the
        // shared (now Blue-only) values, so the SMS panel keeps its pinned
        // sections — and joins the rest, now that it renders them all.
        if (!prefs.getBoolean(KEY_QUICK_SMS_SEEDED, false)) {
            prefs.edit().apply {
                QuickSection.entries.forEach { section ->
                    if (!prefs.contains(section.smsPrefKey)) {
                        putBoolean(section.smsPrefKey, quickShown(section, QuickPanel.BLUE))
                    }
                }
                putBoolean(KEY_QUICK_SMS_SEEDED, true)
            }.apply()
        }
        // The gear and the mute became bottom-bar toggles after installs had
        // already stored their set — parseBottomButtons keeps a stored set
        // verbatim, so without this carry-over both would stay off for good
        // (the gear with no way back from the Blue view). Fresh installs get
        // every entry anyway.
        if (!prefs.getBoolean(KEY_BOTTOM_BUTTONS_V2, false)) {
            prefs.getStringSet(KEY_BOTTOM_BUTTONS, null)?.let {
                bottomButtons = migratedBottomButtons(it)
            }
            prefs.edit().putBoolean(KEY_BOTTOM_BUTTONS_V2, true).apply()
        }
    }

    /** Stable bus identity of this install, "blue-smart-<8 hex>". */
    val clientId: String
        get() = prefs.getString(KEY_CLIENT_ID, null) ?: ("blue-smart-" + java.util.UUID.randomUUID().toString().take(8))
            .also { prefs.edit().putString(KEY_CLIENT_ID, it).apply() }

    /** Mode the service last ran in, reused when a media button restarts it. */
    var mode: ServiceMode
        get() = prefs.getString(KEY_MODE, null)
            ?.let { name -> ServiceMode.entries.firstOrNull { it.name == name } }
            ?: ServiceMode.RECORDER
        set(value) = prefs.edit().putString(KEY_MODE, value.name).apply()

    companion object {
        /** A prefs view over an arbitrary [SharedPreferences] — the unit tests' seam. */
        internal fun of(prefs: SharedPreferences) = BluePrefs(prefs)

        const val DEFAULT_BITRATE = 24_000
        val BITRATES = listOf(16_000, 24_000, 32_000)
        const val DEFAULT_MAX_TAKE_SECONDS = 180
        /** 0 = no limit. */
        val MAX_TAKE_CHOICES = listOf(60, 120, 180, 300, 600, 0)
        const val DEFAULT_CATCH_UP_MINUTES = 10
        val CATCH_UP_CHOICES = listOf(1, 5, 10, 30, 60)
        val ENVS = listOf("dev", "beta")

        /** Hands-free defaults and ranges — the web client's settings store is the source of truth. */
        const val DEFAULT_VAD_SILENCE_MS = 1200
        val VAD_SILENCE_RANGE = 500..8_000
        const val DEFAULT_SILENCE_THRESHOLD = 20
        val SILENCE_THRESHOLD_RANGE = 5..100
        const val DEFAULT_TRIM_PAUSE_MS = 1000
        val TRIM_PAUSE_RANGE = 200..4_000

        /**
         * A stored duck mode name; an unknown one — e.g. the retired
         * "VOLUME" mode — reads as [MusicDuckMode.OFF].
         */
        fun parseDuckMode(name: String): MusicDuckMode =
            MusicDuckMode.entries.firstOrNull { it.name == name } ?: MusicDuckMode.OFF

        /**
         * The stored bottom-row toggles: nothing stored (a fresh install)
         * shows them all; a stored set keeps exactly its known names, so a
         * toggle added later stays off — unless a migration carries it over
         * ([migratedBottomButtons]).
         */
        fun parseBottomButtons(names: Set<String>?): Set<BottomBarButton> =
            names?.mapNotNull { name -> BottomBarButton.entries.firstOrNull { it.name == name } }?.toSet()
                ?: BottomBarButton.entries.toSet()

        /**
         * A stored bottom-button set predating [BottomBarButton.SETTINGS_GEAR]
         * and [BottomBarButton.MUTE]: both are added to it once.
         */
        fun migratedBottomButtons(names: Set<String>): Set<BottomBarButton> =
            parseBottomButtons(names) + BottomBarButton.SETTINGS_GEAR + BottomBarButton.MUTE

        /** One HTTPS port per env on the machine's tailnet name. */
        val DEFAULT_SERVER_URLS = mapOf(
            "dev" to "https://example.ts.net:8443",
            "beta" to "https://example.ts.net",
        )

        private val STALE_KEYS = setOf(
            "blue_host", "blue_keeper_port",
            "blue_vad", "blue_no_speech_timeout_ms", "blue_auto_pause_takes",
            "blue_duck_volume_percent", "blue_speak_duck_volume_percent",
        )
        internal const val KEY_CODEC = "blue_codec"
        internal const val KEY_BITRATE = "blue_bitrate"
        internal const val KEY_SERVER_URL = "blue_server_url_"
        internal const val KEY_AUTH_USER = "blue_auth_user_"
        internal const val KEY_AUTH_CRED = "blue_auth_cred_"
        const val KEY_ENV = "blue_env"
        private const val KEY_MODE = "blue_service_mode"
        const val KEY_MEDIA_BUTTONS = "blue_media_buttons"
        const val KEY_MEDIA_KEYS_ROUTE = "blue_media_keys_route"
        const val KEY_LAST_VIEW = "blue_last_view"
        /** Prefix of the slot→action remap: `blue_media_map_<slot key>` stores a [MediaAction] name. */
        const val KEY_MEDIA_MAP = "blue_media_map_"
        const val KEY_MAX_TAKE = "blue_max_take_seconds"
        const val KEY_START_ORIGINS = "blue_start_origins"
        const val KEY_BOTTOM_BUTTONS = "blue_bottom_buttons"
        /** One-time flag: the stored set gained the gear and mute entries. */
        private const val KEY_BOTTOM_BUTTONS_V2 = "blue_bottom_buttons_v2"
        const val KEY_QUICK_PREFIX = "blue_quick_show_"
        /** Pin flags of the SMS view's panel; the Blue panel keeps [KEY_QUICK_PREFIX]. */
        const val KEY_QUICK_SMS_PREFIX = "blue_quick_sms_show_"
        /** One-time flag: the SMS panel's pins seeded from the shared flags. */
        private const val KEY_QUICK_SMS_SEEDED = "blue_quick_sms_seeded"
        /** Pre-quick-settings flags of the Audio sections, migrated on first read. */
        private const val LEGACY_GEAR_PREFIX = "blue_gear_show_"

        /** A stored key of either panel's pin flags — the change-listener filter. */
        fun isQuickPinKey(key: String?): Boolean =
            key?.startsWith(KEY_QUICK_PREFIX) == true || key?.startsWith(KEY_QUICK_SMS_PREFIX) == true
        internal const val KEY_SPEAK_REPLIES = "blue_speak_replies"
        internal const val KEY_SPEAK_LAST_ONLY = "blue_speak_last_only"
        internal const val KEY_SPEAK_SENT = "blue_speak_sent"
        internal const val KEY_SPEAK_AUTOMATED = "blue_speak_automated"
        internal const val KEY_CATCH_UP = "blue_catch_up_minutes"
        private const val KEY_CLIENT_ID = "blue_client_id"
        internal const val KEY_DISPATCH_BACKEND = "blue_dispatch_backend|"
        internal const val KEY_FOCUS = "blue_focus_ref|"
        internal const val KEY_SECRETARY_AGENT = "blue_secretary_agent"
        internal const val KEY_SECRETARY_MODEL = "blue_secretary_model"
        const val KEY_HANDS_FREE = "blue_hands_free"
        const val KEY_MUTED = "blue_muted"
        internal const val KEY_REARM_ON_REPLY = "blue_rearm_on_reply"
        internal const val KEY_MUSIC_DUCK_MODE = "blue_music_duck_mode"
        internal const val KEY_DUCK_STRENGTH = "blue_duck_strength"
        internal const val KEY_DUCK_SPLIT = "blue_duck_split"
        internal const val KEY_SPEAK_DUCK_MODE = "blue_speak_duck_mode"
        internal const val KEY_SPEAK_DUCK_STRENGTH = "blue_speak_duck_strength"
        internal const val KEY_VAD_SILENCE_MS = "blue_vad_silence_ms"
        const val KEY_SILENCE_THRESHOLD = "blue_silence_threshold"
        const val KEY_THRESHOLD_ENABLED = "blue_threshold_enabled"
        internal const val KEY_TRIM_SILENCES = "blue_trim_silences"
        internal const val KEY_TRIM_PAUSE_MS = "blue_trim_pause_ms"
    }
}
