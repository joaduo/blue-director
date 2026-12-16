package com.bluesmart.recorder.blue

import com.bluesmart.recorder.audio.DuckStrength
import com.bluesmart.recorder.audio.MusicDuckMode

var BluePrefs.codec: BlueCodec
    get() = prefs.getString(BluePrefs.KEY_CODEC, null)
        ?.let { name -> BlueCodec.entries.firstOrNull { it.name == name } }
        ?: BlueCodec.OPUS
    set(value) = prefs.edit().putString(BluePrefs.KEY_CODEC, value.name).apply()

/** Opus bitrate in bits per second. */
var BluePrefs.bitrate: Int
    get() = prefs.getInt(BluePrefs.KEY_BITRATE, BluePrefs.DEFAULT_BITRATE)
    set(value) = prefs.edit().putInt(BluePrefs.KEY_BITRATE, value).apply()

/** A take in blue mode stops by itself (and is sent) after this many seconds; 0 = no limit. */
var BluePrefs.maxTakeSeconds: Int
    get() = prefs.getInt(BluePrefs.KEY_MAX_TAKE, BluePrefs.DEFAULT_MAX_TAKE_SECONDS)
    set(value) = prefs.edit().putInt(BluePrefs.KEY_MAX_TAKE, value).apply()

/** Origin classes allowed to start a take in blue mode. Any origin can stop one. */
var BluePrefs.startOrigins: Set<OriginClass>
    get() = prefs.getStringSet(BluePrefs.KEY_START_ORIGINS, null)
        ?.mapNotNull { name -> OriginClass.entries.firstOrNull { it.name == name } }
        ?.toSet()
        ?: OriginClass.entries.toSet()
    set(value) = prefs.edit().putStringSet(BluePrefs.KEY_START_ORIGINS, value.map { it.name }.toSet()).apply()

/** Read the agent's replies to our takes aloud. */
var BluePrefs.speakReplies: Boolean
    get() = prefs.getBoolean(BluePrefs.KEY_SPEAK_REPLIES, true)
    set(value) = prefs.edit().putBoolean(BluePrefs.KEY_SPEAK_REPLIES, value).apply()

/**
 * On (the default): a turn's intermediate agent messages are not
 * read — only its last message is spoken at the turn's end. Off:
 * every reply message is read as it lands.
 */
var BluePrefs.speakLastOnly: Boolean
    get() = prefs.getBoolean(BluePrefs.KEY_SPEAK_LAST_ONLY, true)
    set(value) = prefs.edit().putBoolean(BluePrefs.KEY_SPEAK_LAST_ONLY, value).apply()

/** Speak replies to automated turns (a dispatched agent finished) when the server picks this phone. */
var BluePrefs.speakAutomated: Boolean
    get() = prefs.getBoolean(BluePrefs.KEY_SPEAK_AUTOMATED, true)
    set(value) = prefs.edit().putBoolean(BluePrefs.KEY_SPEAK_AUTOMATED, value).apply()

/** Say "Sent" after a successful upload (errors are always spoken). */
var BluePrefs.speakSent: Boolean
    get() = prefs.getBoolean(BluePrefs.KEY_SPEAK_SENT, true)
    set(value) = prefs.edit().putBoolean(BluePrefs.KEY_SPEAK_SENT, value).apply()

/** Replies older than this (e.g. replayed after a reconnect) are shown, not spoken. */
var BluePrefs.catchUpMinutes: Int
    get() = prefs.getInt(BluePrefs.KEY_CATCH_UP, BluePrefs.DEFAULT_CATCH_UP_MINUTES)
    set(value) = prefs.edit().putInt(BluePrefs.KEY_CATCH_UP, value).apply()

/**
 * Hands-free loop: the mic reopens by itself after each reply is read.
 * Independent of [muted]: under mute the loop stays selected but
 * suspended — the toggle reads on, the mic never opens by itself.
 */
var BluePrefs.handsFree: Boolean
    get() = prefs.getBoolean(BluePrefs.KEY_HANDS_FREE, false)
    set(value) = prefs.edit().putBoolean(BluePrefs.KEY_HANDS_FREE, value).apply()

/**
 * Every sound of the app off — speech and earcons drop; takes keep
 * recording and sending and replies still land in the chat. Leaves
 * [handsFree] untouched: the loop is suspended while muted, restored
 * (never a take by itself) on unmute.
 */
var BluePrefs.muted: Boolean
    get() = prefs.getBoolean(BluePrefs.KEY_MUTED, false)
    set(value) = prefs.edit().putBoolean(BluePrefs.KEY_MUTED, value).apply()

/** A reply meant for this phone and actually heard lifts a paused hands-free loop; the toggle off never re-arms. */
var BluePrefs.rearmOnReply: Boolean
    get() = prefs.getBoolean(BluePrefs.KEY_REARM_ON_REPLY, false)
    set(value) = prefs.edit().putBoolean(BluePrefs.KEY_REARM_ON_REPLY, value).apply()

/** How music playing on the phone is quieted while a blue take records. */
var BluePrefs.musicDuckMode: MusicDuckMode
    get() = prefs.getString(BluePrefs.KEY_MUSIC_DUCK_MODE, null)
        ?.let(BluePrefs::parseDuckMode)
        ?: MusicDuckMode.OFF
    set(value) = prefs.edit().putString(BluePrefs.KEY_MUSIC_DUCK_MODE, value.name).apply()

/** Strength of [MusicDuckMode.DUCK]. */
var BluePrefs.duckStrength: DuckStrength
    get() = prefs.getString(BluePrefs.KEY_DUCK_STRENGTH, null)
        ?.let { name -> DuckStrength.entries.firstOrNull { it.name == name } }
        ?: DuckStrength.MEDIUM
    set(value) = prefs.edit().putString(BluePrefs.KEY_DUCK_STRENGTH, value.name).apply()

/**
 * On: Blue's speech gets its own criterion below; off (the default):
 * the take's settings quiet the music while Blue speaks too.
 */
var BluePrefs.duckSplit: Boolean
    get() = prefs.getBoolean(BluePrefs.KEY_DUCK_SPLIT, false)
    set(value) = prefs.edit().putBoolean(BluePrefs.KEY_DUCK_SPLIT, value).apply()

/** [duckSplit] on: music while Blue speaks; defaults to the take's mode. */
var BluePrefs.speakDuckMode: MusicDuckMode
    get() = prefs.getString(BluePrefs.KEY_SPEAK_DUCK_MODE, null)
        ?.let(BluePrefs::parseDuckMode)
        ?: musicDuckMode
    set(value) = prefs.edit().putString(BluePrefs.KEY_SPEAK_DUCK_MODE, value.name).apply()

/** [duckSplit] on: strength of [speakDuckMode]'s [MusicDuckMode.DUCK]. */
var BluePrefs.speakDuckStrength: DuckStrength
    get() = prefs.getString(BluePrefs.KEY_SPEAK_DUCK_STRENGTH, null)
        ?.let { name -> DuckStrength.entries.firstOrNull { it.name == name } }
        ?: duckStrength
    set(value) = prefs.edit().putString(BluePrefs.KEY_SPEAK_DUCK_STRENGTH, value.name).apply()

/** The criterion applied while a take records. */
val BluePrefs.recordDuck: DuckSettings
    get() = DuckSettings(musicDuckMode, duckStrength)

/** The criterion applied while Blue speaks: its own when [duckSplit], else the take's. */
val BluePrefs.speechDuck: DuckSettings
    get() = if (duckSplit) {
        DuckSettings(speakDuckMode, speakDuckStrength)
    } else {
        recordDuck
    }

/**
 * Hands-free's single silence window (ms), [BluePrefs.VAD_SILENCE_RANGE]: this
 * much quiet ends the take — sent if it had voice, discarded if speech
 * never started. The VAD is implicit in hands-free, there is no switch.
 */
var BluePrefs.vadSilenceMs: Int
    get() = prefs.getInt(BluePrefs.KEY_VAD_SILENCE_MS, BluePrefs.DEFAULT_VAD_SILENCE_MS)
        .coerceIn(BluePrefs.VAD_SILENCE_RANGE)
    set(value) = prefs.edit().putInt(BluePrefs.KEY_VAD_SILENCE_MS, value).apply()

/**
 * The local voice threshold decides voice/silence per frame (silence
 * filter, VAD, trimming). Off = no local decision at all: every frame
 * counts as voice and the server's VAD is the only authority.
 */
var BluePrefs.thresholdEnabled: Boolean
    get() = prefs.getBoolean(BluePrefs.KEY_THRESHOLD_ENABLED, true)
    set(value) = prefs.edit().putBoolean(BluePrefs.KEY_THRESHOLD_ENABLED, value).apply()

/** RMS×1000 voice level: takes that never reach it are pure silence and not sent. */
var BluePrefs.silenceThreshold: Int
    get() = prefs.getInt(BluePrefs.KEY_SILENCE_THRESHOLD, BluePrefs.DEFAULT_SILENCE_THRESHOLD)
        .coerceIn(BluePrefs.SILENCE_THRESHOLD_RANGE)
    set(value) = prefs.edit().putInt(BluePrefs.KEY_SILENCE_THRESHOLD, value).apply()

/** Compress silences out of the take before upload. */
var BluePrefs.trimSilences: Boolean
    get() = prefs.getBoolean(BluePrefs.KEY_TRIM_SILENCES, true)
    set(value) = prefs.edit().putBoolean(BluePrefs.KEY_TRIM_SILENCES, value).apply()

/** Pauses longer than this (ms) collapse to a short breath; [BluePrefs.TRIM_PAUSE_RANGE]. */
var BluePrefs.trimPauseMs: Int
    get() = prefs.getInt(BluePrefs.KEY_TRIM_PAUSE_MS, BluePrefs.DEFAULT_TRIM_PAUSE_MS)
        .coerceIn(BluePrefs.TRIM_PAUSE_RANGE)
    set(value) = prefs.edit().putInt(BluePrefs.KEY_TRIM_PAUSE_MS, value).apply()
