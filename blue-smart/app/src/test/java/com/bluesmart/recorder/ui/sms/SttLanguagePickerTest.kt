package com.bluesmart.recorder.ui.sms

import com.bluesmart.recorder.FakeSharedPreferences
import com.bluesmart.recorder.stt.EngineKind
import com.bluesmart.recorder.stt.LanguageCatalog
import com.bluesmart.recorder.stt.LanguageInfo
import com.bluesmart.recorder.stt.LanguageStatus
import com.bluesmart.recorder.stt.SttPrefs
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/** The SMS STT language picker: chip toggles, the per-engine offer cache and custom tags. */
class SttLanguagePickerTest {

    @Test
    fun chipToggleRoundTripsThroughPrefs() {
        val prefs = SttPrefs.of(FakeSharedPreferences())
        var selected = prefs.languages(EngineKind.ANDROID_ON_DEVICE)
        selected = toggleTag(selected, "es-AR")
        selected = toggleTag(selected, "en-US")
        prefs.setLanguages(EngineKind.ANDROID_ON_DEVICE, selected)
        assertEquals(listOf("es-AR", "en-US"), prefs.languages(EngineKind.ANDROID_ON_DEVICE))

        selected = toggleTag(prefs.languages(EngineKind.ANDROID_ON_DEVICE), "es-AR")
        prefs.setLanguages(EngineKind.ANDROID_ON_DEVICE, selected)
        assertEquals(listOf("en-US"), prefs.languages(EngineKind.ANDROID_ON_DEVICE))
    }

    @Test
    fun toggleKeepsTapOrderSoFirstPickStaysPrimary() {
        val selected = toggleTag(toggleTag(emptyList(), "en-US"), "es-AR")
        assertEquals(listOf("en-US", "es-AR"), selected)
    }

    @Test
    fun engineSwitchReloadsOptionsOncePerEngine() = runBlocking {
        val loads = mutableListOf<EngineKind>()
        val catalog = LanguageCatalog { kind ->
            loads += kind
            listOf(LanguageInfo("${kind.id}-lang", LanguageStatus.INSTALLED))
        }
        assertNull(catalog.peek(EngineKind.MLKIT))
        assertEquals(
            listOf(LanguageInfo("mlkit-lang", LanguageStatus.INSTALLED)),
            catalog.options(EngineKind.MLKIT),
        )
        assertEquals(
            listOf(LanguageInfo("android-ondevice-lang", LanguageStatus.INSTALLED)),
            catalog.options(EngineKind.ANDROID_ON_DEVICE),
        )
        // A second pass over a loaded engine serves the cache, not a reload.
        catalog.options(EngineKind.MLKIT)
        assertEquals(
            listOf(LanguageInfo("mlkit-lang", LanguageStatus.INSTALLED)),
            catalog.peek(EngineKind.MLKIT),
        )
        assertEquals(listOf(EngineKind.MLKIT, EngineKind.ANDROID_ON_DEVICE), loads)
    }

    @Test
    fun savedButUnlistedTagsStayRendered() {
        val prefs = SttPrefs.of(FakeSharedPreferences())
        prefs.setLanguages(EngineKind.MLKIT, listOf("en-US", "x-private"))
        val options = listOf(LanguageInfo("en-US", LanguageStatus.INSTALLED))
        val selected = prefs.languages(EngineKind.MLKIT)
        assertEquals(listOf("x-private"), unlistedTags(options, selected))
        assertEquals(emptyList<String>(), unlistedTags(options, listOf("en-US")))
    }

    @Test
    fun chipLabelsNameTheTag() {
        assertEquals("en-US", languageChipLabel("en-US").substringAfterLast("(").substringBefore(")"))
        assertEquals("x-private", languageChipLabel("x-private"))
    }
}
