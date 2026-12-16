package com.bluesmart.recorder.e2e

import android.util.Log
import androidx.test.ext.junit.runners.AndroidJUnit4
import com.google.android.gms.tasks.Tasks
import com.google.mlkit.nl.languageid.LanguageIdentification
import org.junit.Assert.assertEquals
import org.junit.Test
import org.junit.runner.RunWith
import java.util.concurrent.TimeUnit

/**
 * On-device check of the bundled ML Kit Language ID on SMS-length
 * replies — the model [com.bluesmart.recorder.sms.SmsLangDetect] wraps.
 * Every score lands in logcat under [TAG] (the short-text contingency
 * data: whether the 0.5 floor holds on one-word replies); the
 * clear-cut cases assert their language so the suite catches a broken
 * or missing model.
 */
@Fast
@RunWith(AndroidJUnit4::class)
class LangDetectTest {

    private fun scored(text: String): List<Pair<String, Float>> =
        Tasks.await(
            LanguageIdentification.getClient().identifyPossibleLanguages(text),
            10, TimeUnit.SECONDS,
        ).map { it.languageTag to it.confidence }

    @Test
    fun typicalRepliesDetectTheirLanguage() {
        val battery = listOf(
            "Claro, te aviso apenas esté todo listo." to "es",
            "Perfecto, quedo atento a cualquier novedad." to "es",
            "Sure, I'll let you know as soon as it's ready." to "en",
            "Got it, I'll check and get back to you." to "en",
        )
        for ((text, expected) in battery) {
            val scores = scored(text)
            Log.i(TAG, "\"$text\" -> $scores")
            assertEquals(text, expected, scores.maxByOrNull { it.second }?.first)
        }
    }

    @Test
    fun shortRepliesAreLoggedForTheContingency() {
        // No assertions: the logged scores are the data the confidence
        // floor's tuning feeds on — one-word replies are Language ID's
        // weakest case.
        for (text in listOf("dale", "sí, dale", "bueno", "ok", "sure", "got it", "asdf qwer")) {
            Log.i(TAG, "\"$text\" -> ${scored(text)}")
        }
    }

    companion object {
        private const val TAG = "LangDetectProbe"
    }
}
