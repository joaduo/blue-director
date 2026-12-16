package com.bluesmart.recorder.sms

import com.bluesmart.recorder.log.EventLog
import com.google.mlkit.nl.languageid.LanguageIdentification
import com.google.mlkit.nl.languageid.LanguageIdentifier
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlin.coroutines.resume

/**
 * On-device language detection for inbound replies — the SMS-mode twin
 * of the server-detected `lang` connected replies carry. The bundled
 * ML Kit model runs fully offline (SMS mode exists for no-data
 * situations); ~1 MB inside the APK.
 *
 * [overrideDetect] is the test seam — set it and ML Kit is never
 * touched (same shape as [SmsGateway.overrideSend]).
 */
object SmsLangDetect {

    /**
     * A guess under this confidence is noise — short replies ("ok",
     * "dale") score weakly in every language. Below the floor the
     * caller falls back to the configured language instead of flipping
     * the voice on a coin toss.
     */
    const val CONFIDENCE_FLOOR = 0.5f

    /** The detector [detect] runs; tests swap it to skip ML Kit entirely. */
    @Volatile
    var overrideDetect: (suspend (String) -> String?)? = null

    @Volatile
    private var client: LanguageIdentifier? = null

    private fun client(): LanguageIdentifier =
        client ?: LanguageIdentification.getClient().also { client = it }

    /**
     * The most likely language tag for [text] — null on `und`,
     * low confidence, a detector failure or a blank input. The tag
     * may carry script/region (`zh-Latn`); callers normalize through
     * `Locale.forLanguageTag` like every other lang source.
     */
    suspend fun detect(text: String): String? {
        val hook = overrideDetect
        if (hook != null) return hook(text)
        if (text.isBlank()) return null
        val scored = suspendCancellableCoroutine<List<Pair<String, Float>>?> { cont ->
            client().identifyPossibleLanguages(text)
                .addOnSuccessListener { langs ->
                    cont.resume(langs.map { it.languageTag to it.confidence })
                }
                .addOnFailureListener {
                    EventLog.debug("sms: lang detect failed: ${it.message}")
                    cont.resume(null)
                }
        } ?: return null
        return top(scored).also { tag ->
            EventLog.debug(
                if (tag != null) "sms: reply language detected $tag"
                else "sms: reply language undetermined — configured fallback"
            )
        }
    }

    /**
     * The winning tag of [scored] ((tag, confidence) pairs as ML Kit
     * reports them) — null when the best guess is `und` or under
     * [CONFIDENCE_FLOOR]. Pure: unit tests exercise the floor without
     * the model.
     */
    internal fun top(scored: List<Pair<String, Float>>): String? {
        val best = scored.maxByOrNull { it.second } ?: return null
        if (best.first == LanguageIdentifier.UNDETERMINED_LANGUAGE_TAG) return null
        return best.first.takeIf { best.second >= CONFIDENCE_FLOOR }
    }
}
