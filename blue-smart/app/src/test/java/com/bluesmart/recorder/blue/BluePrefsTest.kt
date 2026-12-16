package com.bluesmart.recorder.blue

import com.bluesmart.recorder.FakeSharedPreferences
import com.bluesmart.recorder.audio.MusicDuckMode
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class BluePrefsTest {

    @Test
    fun knownDuckModesParse() {
        MusicDuckMode.entries.forEach { assertEquals(it, BluePrefs.parseDuckMode(it.name)) }
    }

    @Test
    fun retiredVolumeModeReadsAsOff() {
        assertEquals(MusicDuckMode.OFF, BluePrefs.parseDuckMode("VOLUME"))
        assertEquals(MusicDuckMode.OFF, BluePrefs.parseDuckMode("garbage"))
    }

    @Test
    fun quickSectionsHaveDistinctQuickKeys() {
        val keys = QuickSection.entries.flatMap { listOf(it.prefKey, it.smsPrefKey) }
        assertEquals(keys.size, keys.toSet().size)
        assertTrue(QuickSection.entries.all { it.prefKey.startsWith(BluePrefs.KEY_QUICK_PREFIX) })
        assertTrue(QuickSection.entries.all { it.smsPrefKey.startsWith(BluePrefs.KEY_QUICK_SMS_PREFIX) })
    }

    @Test
    fun quickPinsArePerPanel() {
        val prefs = BluePrefs.of(FakeSharedPreferences())
        prefs.setQuickShown(QuickSection.LOG, QuickPanel.SMS, true)
        assertTrue(prefs.quickShown(QuickSection.LOG, QuickPanel.SMS))
        assertFalse(prefs.quickShown(QuickSection.LOG, QuickPanel.BLUE))
        prefs.setQuickShown(QuickSection.LOG, QuickPanel.BLUE, true)
        assertTrue(prefs.quickShown(QuickSection.LOG, QuickPanel.BLUE))
        prefs.setQuickShown(QuickSection.LOG, QuickPanel.SMS, false)
        assertFalse(prefs.quickShown(QuickSection.LOG, QuickPanel.SMS))
        assertTrue(prefs.quickShown(QuickSection.LOG, QuickPanel.BLUE))
    }

    @Test
    fun smsPinsSeedFromTheSharedFlagsOnce() {
        val shared = FakeSharedPreferences()
        // A pre-split install: the shared flag had the Log pinned, Ducking unpinned.
        shared.edit()
            .putBoolean(BluePrefs.KEY_QUICK_PREFIX + "log", true)
            .putBoolean(BluePrefs.KEY_QUICK_PREFIX + "ducking", false)
            .apply()
        val prefs = BluePrefs.of(shared)
        assertTrue(prefs.quickShown(QuickSection.LOG, QuickPanel.SMS))
        assertFalse(prefs.quickShown(QuickSection.DUCKING, QuickPanel.SMS))
        // Untouched flags seed with their effective value, default included.
        assertTrue(prefs.quickShown(QuickSection.SMS, QuickPanel.SMS))
        // The seed ran once: a later unpin survives the next instance.
        prefs.setQuickShown(QuickSection.SMS, QuickPanel.SMS, false)
        assertFalse(BluePrefs.of(shared).quickShown(QuickSection.SMS, QuickPanel.SMS))
        assertTrue(BluePrefs.of(shared).quickShown(QuickSection.SMS, QuickPanel.BLUE))
    }

    @Test
    fun quickSectionsFiltersPerPanel() {
        val prefs = BluePrefs.of(FakeSharedPreferences())
        QuickSection.entries.forEach {
            prefs.setQuickShown(it, QuickPanel.BLUE, false)
            prefs.setQuickShown(it, QuickPanel.SMS, false)
        }
        prefs.setQuickShown(QuickSection.TAKES, QuickPanel.BLUE, true)
        prefs.setQuickShown(QuickSection.STT, QuickPanel.SMS, true)
        assertEquals(setOf(QuickSection.TAKES), prefs.quickSections(QuickPanel.BLUE))
        assertEquals(setOf(QuickSection.STT), prefs.quickSections(QuickPanel.SMS))
    }

    @Test
    fun legacyAudioKeysKeepTheirSuffix() {
        // The migration maps blue_gear_show_<x> onto blue_quick_show_<x>.
        listOf("bottom_bar", "microphone", "takes", "detection", "ducking").forEach { suffix ->
            assertTrue(QuickSection.entries.any { it.prefKey == BluePrefs.KEY_QUICK_PREFIX + suffix })
        }
    }

    @Test
    fun onlyTheEverydaySectionsArePinnedByDefault() {
        assertEquals(
            setOf(
                QuickSection.BOTTOM_BAR,
                QuickSection.TAKES,
                QuickSection.DETECTION,
                QuickSection.ENVIRONMENT,
                QuickSection.SMS,
                QuickSection.SMS_BOTTOM_BAR,
            ),
            QuickSection.entries.filter { it.quickDefault }.toSet(),
        )
    }

    @Test
    fun sectionsGroupByScreenInPanelOrder() {
        assertEquals(
            listOf(QuickSection.REPLIES, QuickSection.VOICE, QuickSection.PLAYBACK),
            QuickSection.of(QuickScreen.VOICE),
        )
        assertEquals(
            listOf(QuickSection.ENVIRONMENT, QuickSection.CREDENTIALS),
            QuickSection.of(QuickScreen.CONNECTION),
        )
        assertEquals(QuickSection.entries, QuickScreen.entries.flatMap { QuickSection.of(it) })
    }

    @Test
    fun freshInstallShowsEveryBottomButton() {
        assertEquals(BottomBarButton.entries.toSet(), BluePrefs.parseBottomButtons(null))
    }

    @Test
    fun storedBottomButtonsKeepOnlyKnownNames() {
        // An existing install's set predates TEXT_ENTRY: it stays off.
        assertEquals(
            setOf(BottomBarButton.MEDIA_BUTTONS, BottomBarButton.HANDS_FREE),
            BluePrefs.parseBottomButtons(setOf("MEDIA_BUTTONS", "HANDS_FREE", "RETIRED")),
        )
        assertEquals(setOf(BottomBarButton.TEXT_ENTRY), BluePrefs.parseBottomButtons(setOf("TEXT_ENTRY")))
        assertEquals(emptySet<BottomBarButton>(), BluePrefs.parseBottomButtons(emptySet()))
    }

    @Test
    fun textPromptIsABottomButton() {
        assertEquals("Text prompt", BottomBarButton.TEXT_ENTRY.label)
    }

    @Test
    fun muteLeavesHandsFreeSelected() {
        // Mute suspends the loop, it does not clear the pref — unmute
        // restores it (and never starts a take by itself).
        val prefs = BluePrefs.of(FakeSharedPreferences())
        prefs.handsFree = true
        assertTrue(prefs.handsFree)
        prefs.muted = true
        assertTrue(prefs.muted)
        assertTrue(prefs.handsFree)
        prefs.muted = false
        assertTrue(prefs.handsFree)
    }

    @Test
    fun handsFreeLeavesMuteSelected() {
        val prefs = BluePrefs.of(FakeSharedPreferences())
        prefs.muted = true
        assertTrue(prefs.muted)
        prefs.handsFree = true
        assertTrue(prefs.handsFree)
        assertTrue(prefs.muted)
    }

    @Test
    fun bothMayBeOff() {
        val prefs = BluePrefs.of(FakeSharedPreferences())
        prefs.muted = false
        prefs.handsFree = false
        assertFalse(prefs.muted)
        assertFalse(prefs.handsFree)
    }

    @Test
    fun mutePersistsAcrossInstances() {
        val shared = FakeSharedPreferences()
        BluePrefs.of(shared).muted = true
        assertTrue(BluePrefs.of(shared).muted)
    }

    @Test
    fun speakLastOnlyDefaultsToOn() {
        assertTrue(BluePrefs.of(FakeSharedPreferences()).speakLastOnly)
    }

    @Test
    fun speakLastOnlyPersistsAcrossInstances() {
        val shared = FakeSharedPreferences()
        BluePrefs.of(shared).speakLastOnly = false
        assertFalse(BluePrefs.of(shared).speakLastOnly)
    }

    @Test
    fun storedBottomButtonsGainGearAndMuteOnce() {
        val shared = FakeSharedPreferences()
        shared.edit().putStringSet(BluePrefs.KEY_BOTTOM_BUTTONS, setOf("MEDIA_BUTTONS", "HANDS_FREE")).apply()
        assertEquals(
            setOf(
                BottomBarButton.MEDIA_BUTTONS,
                BottomBarButton.HANDS_FREE,
                BottomBarButton.SETTINGS_GEAR,
                BottomBarButton.MUTE,
            ),
            BluePrefs.of(shared).bottomButtons,
        )
        // A removal after the migration survives the next init — it ran once.
        BluePrefs.of(shared).bottomButtons = setOf(BottomBarButton.MEDIA_BUTTONS)
        assertEquals(setOf(BottomBarButton.MEDIA_BUTTONS), BluePrefs.of(shared).bottomButtons)
    }

    @Test
    fun freshInstallStillShowsEveryBottomButton() {
        // Nothing stored: the migration has nothing to carry over.
        assertEquals(BottomBarButton.entries.toSet(), BluePrefs.of(FakeSharedPreferences()).bottomButtons)
    }

    @Test
    fun mediaKeysRouteDefaultsToAutoAndPersists() {
        val shared = FakeSharedPreferences()
        assertEquals(MediaKeysRoute.AUTO, BluePrefs.of(shared).mediaKeysRoute)
        BluePrefs.of(shared).mediaKeysRoute = MediaKeysRoute.SMS
        assertEquals(MediaKeysRoute.SMS, BluePrefs.of(shared).mediaKeysRoute)
        // A name written by a newer build never breaks the read.
        shared.edit().putString(BluePrefs.KEY_MEDIA_KEYS_ROUTE, "WIDGET").apply()
        assertEquals(MediaKeysRoute.AUTO, BluePrefs.of(shared).mediaKeysRoute)
    }

    @Test
    fun lastViewDefaultsToBlueAndPersists() {
        val shared = FakeSharedPreferences()
        assertEquals(ChatView.BLUE, BluePrefs.of(shared).lastView)
        BluePrefs.of(shared).lastView = ChatView.SMS
        assertEquals(ChatView.SMS, BluePrefs.of(shared).lastView)
    }

    @Test
    fun focusRefIsPerEnvAndNullMeansCoupled() {
        val prefs = BluePrefs.of(FakeSharedPreferences())
        assertEquals(null, prefs.focusRef("dev"))
        prefs.setFocusRef("dev", "2026-11-28#003")
        assertEquals("2026-11-28#003", prefs.focusRef("dev"))
        assertEquals(null, prefs.focusRef("beta"))
        prefs.setFocusRef("dev", null)
        assertEquals(null, prefs.focusRef("dev"))
    }
}
