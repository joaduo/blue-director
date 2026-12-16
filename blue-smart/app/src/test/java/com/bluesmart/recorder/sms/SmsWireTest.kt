package com.bluesmart.recorder.sms

import android.content.SharedPreferences
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BottomBarButton
import com.bluesmart.recorder.blue.bottomButtons
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files

/** An in-memory [SharedPreferences]: the unit-test seam of [SmsPrefs.of]. */
private class FakeSharedPreferences : SharedPreferences {

    private val map = HashMap<String, Any?>()

    override fun getAll(): MutableMap<String, *> = HashMap(map)
    override fun getString(key: String, defValue: String?): String? = map[key] as? String ?: defValue
    @Suppress("UNCHECKED_CAST")
    override fun getStringSet(key: String, defValues: Set<String>?): Set<String>? =
        map[key] as? Set<String> ?: defValues
    override fun getInt(key: String, defValue: Int): Int = map[key] as? Int ?: defValue
    override fun getLong(key: String, defValue: Long): Long = map[key] as? Long ?: defValue
    override fun getFloat(key: String, defValue: Float): Float = map[key] as? Float ?: defValue
    override fun getBoolean(key: String, defValue: Boolean): Boolean = map[key] as? Boolean ?: defValue
    override fun contains(key: String): Boolean = map.containsKey(key)
    override fun edit(): SharedPreferences.Editor = Editor()
    override fun registerOnSharedPreferenceChangeListener(
        listener: SharedPreferences.OnSharedPreferenceChangeListener,
    ) = Unit
    override fun unregisterOnSharedPreferenceChangeListener(
        listener: SharedPreferences.OnSharedPreferenceChangeListener,
    ) = Unit

    private inner class Editor : SharedPreferences.Editor {
        private val writes = LinkedHashMap<String, Any?>()
        private val removals = LinkedHashSet<String>()

        override fun putString(key: String, value: String?) = apply { writes[key] = value }
        override fun putStringSet(key: String, values: Set<String>?) = apply { writes[key] = values }
        override fun putInt(key: String, value: Int) = apply { writes[key] = value }
        override fun putLong(key: String, value: Long) = apply { writes[key] = value }
        override fun putFloat(key: String, value: Float) = apply { writes[key] = value }
        override fun putBoolean(key: String, value: Boolean) = apply { writes[key] = value }
        override fun remove(key: String) = apply { removals += key }
        override fun clear() = apply { map.clear() }
        override fun commit(): Boolean {
            apply()
            return true
        }
        override fun apply() {
            removals.forEach { map -= it }
            writes.forEach { (key, value) -> map[key] = value }
        }
    }
}

class SmsHeaderTest {

    @Test
    fun noHeaderPassesThrough() {
        assertEquals(emptyMap<String, String>() to "hola", SmsHeader.parse("hola"))
        assertEquals("", SmsHeader.format(emptyMap()))
    }

    @Test
    fun headerSplitsFromBody() {
        assertEquals(
            mapOf("v" to "all", "mus" to "1") to "body\nnext",
            SmsHeader.parse("__hdr v=all mus=1\nbody\nnext"),
        )
    }

    @Test
    fun headerOnlyMessageHasEmptyBody() {
        assertEquals(mapOf("mus" to "on") to "", SmsHeader.parse("__hdr mus=on"))
    }

    @Test
    fun lookAlikePrefixIsNotAHeader() {
        // "__hdr" must stand alone: "__hdrs v=all" is body text, "__hdr v"
        // (no '=') yields a field-less header that still leaves the body.
        assertEquals(emptyMap<String, String>() to "__hdrx v=all\nb", SmsHeader.parse("__hdrx v=all\nb"))
        assertEquals(emptyMap<String, String>() to "b", SmsHeader.parse("__hdr v\nb"))
    }

    @Test
    fun formatRoundTripsThroughParse() {
        val fields = linkedMapOf("v" to "all", "mode" to "dec")
        val wire = SmsHeader.format(fields) + "\npayload"
        assertEquals(fields to "payload", SmsHeader.parse(wire))
    }

    @Test
    fun payloadIsWhatTtsReads() {
        assertEquals("respuesta", SmsHeader.payload("__hdr v=all\nrespuesta  "))
        assertEquals("respuesta", SmsHeader.payload("respuesta"))
    }
}

class SmsPduTest {

    /** A minimal SMSC-prefixed SMS-DELIVER PDU: zero-length SMSC, then the first octet. */
    private fun pdu(udhi: Boolean) = byteArrayOf(0, if (udhi) 0x44 else 0x04, 0, 0)

    private fun hex(s: String): ByteArray =
        ByteArray(s.length / 2) { s.substring(it * 2, it * 2 + 2).toInt(16).toByte() }

    /** [udh] plus a UCS-2 "Hola!" — the TP-UD of an accented message. */
    private fun ud(vararg udh: Byte): ByteArray =
        udh + byteArrayOf(0, 0x48, 0, 0x6F, 0, 0x6C, 0, 0x61, 0, 0x21)

    private fun concat8(ref: Int, total: Int, seq: Int): ByteArray =
        ud(5, 0, 3, ref.toByte(), total.toByte(), seq.toByte())

    /**
     * An SMS-DELIVER TPDU of a UCS-2 message part (a synthetic
     * sender) without the SMSC prefix — `pdu[0]` already is the
     * first octet, the layout some stacks return from `getPdu()`.
     */
    private fun bareTpdu(
        firstOctet: Byte = 0x44,
        userData: ByteArray = concat8(0x26, 3, 2),
    ): ByteArray =
        byteArrayOf(
            firstOctet,                          // SMS-DELIVER first octet
            0x0B, 0x91.toByte(),                 // TP-OA: 11 digits, international
            0x20, 0x16, 0x55, 0x15, 0x32, 0xF4.toByte(), // synthetic sender, BCD
            0x00,                                // TP-PID
            0x08,                                // TP-DCS: UCS-2
            0x62, 0x12, 0x12, 0x15, 0x30, 0x00, 0x00, // TP-SCTS
            userData.size.toByte(),              // TP-UDL (octets for UCS-2)
        ) + userData

    /**
     * A synthetic fixture shaped like a real MediaTek RIL capture:
     * part 1/2 of a GSM-7 concat SMS — SMSC-prefixed, UDH (ref 0x2A)
     * inside the PDU's own TP-UD, while `getUserData()` returned the
     * payload with the UDH already stripped. The body tail past the
     * capture is padded: the parser never reads it.
     */
    private val capturedPdu1 = hex(
        "07914519010000f0440ba12016551532f4000062212191213329a00500032a0201" +
            "82f17a1a640f83de74f91bd42ebbe7",
    ).let { head -> head + ByteArray(167 - head.size) }
    private val capturedUd1 = hex("82f17a1a640f83de74f91bd42ebbe761")

    /** Same capture, part 2/2 (ref 0x2A, seq 2). */
    private val capturedPdu2 = hex(
        "07914519010000f0440ba12016551532f4000062212191215429360500032a0202" +
            "deeeb09bfc0689d36537a8ec0695e7",
    ).let { head -> head + ByteArray(75 - head.size) }
    private val capturedUd2 = hex("deeeb09bfc0689d36537a8ec0695e7f4")

    @Test
    fun noUdhiAndNoUdhMeansNoConcat() {
        // No UDHI evidence and a body that is not a valid UDH → single.
        assertNull(SmsPdu.concatInfo(pdu(udhi = false), "hola".toByteArray()))
        assertNull(SmsPdu.concatInfo(pdu(udhi = true), byteArrayOf()))
        assertNull(SmsPdu.concatInfo(null, concat8(7, 2, 1)))
    }

    @Test
    fun concat8ParsesRefTotalSeq() {
        assertEquals(
            SmsConcat(ref = 0x2A, total = 3, seq = 2),
            SmsPdu.concatInfo(pdu(udhi = true), concat8(0x2A, 3, 2)),
        )
    }

    @Test
    fun concat16ParsesWideRef() {
        val ud = byteArrayOf(6, 0x08, 4, 0x12, 0x34, 2, 1) + "x".toByteArray()
        assertEquals(SmsConcat(ref = 0x1234, total = 2, seq = 1), SmsPdu.concatInfo(pdu(true), ud))
    }

    @Test
    fun capturedPduFindsUdhInsideTheRawPdu() {
        // The on-device failure: a well-formed SMSC-prefixed PDU whose
        // TP-UDH lived only in the raw PDU — getUserData() had already
        // stripped it, so every part was delivered as a single.
        assertEquals(
            SmsConcat(ref = 0x2A, total = 2, seq = 1),
            SmsPdu.concatInfo(capturedPdu1, capturedUd1),
        )
        assertEquals(
            SmsConcat(ref = 0x2A, total = 2, seq = 2),
            SmsPdu.concatInfo(capturedPdu2, capturedUd2),
        )
    }

    @Test
    fun bareTpduWithoutSmscPrefixParses() {
        assertEquals(
            SmsConcat(ref = 0x26, total = 3, seq = 2),
            SmsPdu.concatInfo(bareTpdu(), concat8(0x26, 3, 2)),
        )
    }

    @Test
    fun smscPrefixedTpduParsesTheSame() {
        val smsc = byteArrayOf(7, 0x91.toByte(), 0x97.toByte(), 0x71, 0x10, 0x50, 0x50, 0x00)
        assertEquals(
            SmsConcat(ref = 0x26, total = 3, seq = 2),
            SmsPdu.concatInfo(smsc + bareTpdu(), concat8(0x26, 3, 2)),
        )
    }

    @Test
    fun wellFormedUdhIsAcceptedWithoutUdhi() {
        // Last-resort heuristic: a PDU layout where no first-octet
        // location shows UDHI, but the user data opens with a valid
        // UDH carrying a concat IEI.
        assertEquals(
            SmsConcat(ref = 7, total = 2, seq = 1),
            SmsPdu.concatInfo(byteArrayOf(0x7B), concat8(7, 2, 1)),
        )
        assertEquals(
            SmsConcat(ref = 7, total = 2, seq = 1),
            SmsPdu.concatInfo(pdu(udhi = false), concat8(7, 2, 1)),
        )
    }

    @Test
    fun userDataHeuristicRejectsImpreciseUdh() {
        val oddPdu = byteArrayOf(0x7B) // no UDHI evidence → strict mode
        // One stray byte inside the declared UDHL is a malformed header.
        assertNull(SmsPdu.concatInfo(oddPdu, ud(6, 0, 3, 7, 2, 1, 0xFF.toByte())))
        // Sane-looking but nonsense concat values are rejected too.
        assertNull(SmsPdu.concatInfo(oddPdu, concat8(7, 1, 1)))
        assertNull(SmsPdu.concatInfo(oddPdu, concat8(7, 2, 3)))
    }

    @Test
    fun pduUdhToleratesStrayByteWhenUdhiSet() {
        // The UDHI flag vouches for the header inside the PDU itself:
        // a stray byte inside UDHL does not void the concat IEI.
        val sloppy = bareTpdu(userData = ud(6, 0, 3, 7, 2, 1, 0xFF.toByte()))
        assertEquals(
            SmsConcat(ref = 7, total = 2, seq = 1),
            SmsPdu.concatInfo(sloppy, "texto".toByteArray()),
        )
    }
}

class SmsReassemblerTest {

    @Test
    fun singlePartReturnsImmediately() {
        assertEquals("hello", SmsReassembler.add("+1", 1, 1, 1, "hello"))
    }

    @Test
    fun outOfOrderPartsJoinOnCompletion() {
        assertNull(SmsReassembler.add("+1", 9, 2, 3, "B"))
        assertNull(SmsReassembler.add("+1", 9, 3, 3, "C"))
        assertEquals("ABC", SmsReassembler.add("+1", 9, 1, 3, "A"))
    }

    @Test
    fun differentSendersAndRefsStaySeparate() {
        assertNull(SmsReassembler.add("+1", 9, 1, 2, "A1"))
        assertNull(SmsReassembler.add("+2", 9, 1, 2, "B1"))
        assertNull(SmsReassembler.add("+1", 8, 1, 2, "C1"))
        assertEquals("A1A2", SmsReassembler.add("+1", 9, 2, 2, "A2"))
        assertEquals("B1B2", SmsReassembler.add("+2", 9, 2, 2, "B2"))
        assertEquals("C1C2", SmsReassembler.add("+1", 8, 2, 2, "C2"))
    }
}

class SmsStoreTest {

    private fun store(): Pair<File, SmsStore> {
        val dir = Files.createTempDirectory("sms-store").toFile()
        return File(dir, SmsStore.FILE_NAME) to SmsStore(File(dir, SmsStore.FILE_NAME))
    }

    @Test
    fun appendSurvivesReload() {
        val (file, store) = store()
        store.append(SmsDir.OUT, "__hdr v=all\nhola", 10, SmsStatus.PENDING)
        store.append(SmsDir.IN, "__hdr mus=on\nchau", 20)

        val reloaded = SmsStore(file).entries.value
        assertEquals(2, reloaded.size)
        assertEquals("__hdr v=all\nhola", reloaded[0].text)
        assertEquals(SmsStatus.PENDING, reloaded[0].status)
        assertEquals(SmsDir.IN, reloaded[1].dir)
    }

    @Test
    fun updatePersistsTheStatusFlip() {
        val (file, store) = store()
        val entry = store.append(SmsDir.OUT, "hola", 10, SmsStatus.PENDING)
        store.update(entry.id) { it.copy(status = SmsStatus.FAILED) }
        assertEquals(SmsStatus.FAILED, SmsStore(file).entries.value[0].status)
    }

    @Test
    fun clearWipesMemoryAndDisk() {
        val (file, store) = store()
        store.append(SmsDir.OUT, "hola", 10)
        store.clear()
        assertTrue(store.entries.value.isEmpty())
        assertTrue(SmsStore(file).entries.value.isEmpty())
    }
}

class SmsPrefsTest {

    @Test
    fun verbosityDefaultsToLastAndRejectsGarbage() {
        val shared = FakeSharedPreferences()
        assertEquals(SmsPrefs.VERBOSITY_LAST, SmsPrefs.of(shared).verbosity)
        SmsPrefs.of(shared).verbosity = "garbage"
        assertEquals(SmsPrefs.VERBOSITY_LAST, SmsPrefs.of(shared).verbosity)
        SmsPrefs.of(shared).verbosity = SmsPrefs.VERBOSITY_ALL
        assertEquals(SmsPrefs.VERBOSITY_ALL, SmsPrefs.of(shared).verbosity)
    }

    @Test
    fun dirtyFieldsMarkAndClear() {
        val prefs = SmsPrefs.of(FakeSharedPreferences())
        assertTrue(prefs.dirtyFields().isEmpty())
        prefs.markDirty("v")
        prefs.markDirty("v")
        assertEquals(setOf("v"), prefs.dirtyFields())
        prefs.clearDirty(setOf("v"))
        assertTrue(prefs.dirtyFields().isEmpty())
    }

    @Test
    fun serverNumberStoresTrimmed() {
        val prefs = SmsPrefs.of(FakeSharedPreferences())
        prefs.serverNumber = "  +54911 1234 "
        assertEquals("+54911 1234", prefs.serverNumber)
    }

    @Test
    fun subscriptionIdDefaultsToPlatformDefaultAndRoundTrips() {
        val shared = FakeSharedPreferences()
        assertEquals(SmsSim.DEFAULT_SUBSCRIPTION_ID, SmsPrefs.of(shared).subscriptionId)
        SmsPrefs.of(shared).subscriptionId = 7
        assertEquals(7, SmsPrefs.of(shared).subscriptionId)
        SmsPrefs.of(shared).subscriptionId = SmsSim.DEFAULT_SUBSCRIPTION_ID
        assertEquals(SmsSim.DEFAULT_SUBSCRIPTION_ID, SmsPrefs.of(shared).subscriptionId)
    }

    @Test
    fun freshInstallShowsEverySmsBarButton() {
        assertEquals(SmsPrefs.DEFAULT_BOTTOM_BUTTONS, SmsPrefs.of(FakeSharedPreferences()).bottomButtons)
        assertEquals(BottomBarButton.entries.toSet(), SmsPrefs.DEFAULT_BOTTOM_BUTTONS)
    }

    @Test
    fun smsBottomButtonsPersistAcrossInstances() {
        val shared = FakeSharedPreferences()
        SmsPrefs.of(shared).bottomButtons = setOf(
            BottomBarButton.SETTINGS_GEAR,
            BottomBarButton.TEXT_ENTRY,
            BottomBarButton.MUTE,
        )
        assertEquals(
            setOf(BottomBarButton.SETTINGS_GEAR, BottomBarButton.TEXT_ENTRY, BottomBarButton.MUTE),
            SmsPrefs.of(shared).bottomButtons,
        )
    }

    @Test
    fun storedSmsBottomButtonsKeepOnlyKnownNames() {
        // A name written by a newer build is dropped, not cached.
        val shared = FakeSharedPreferences()
        shared.edit()
            .putStringSet(SmsPrefs.KEY_BOTTOM_BUTTONS, setOf("MUTE", "RETIRED"))
            .apply()
        assertEquals(setOf(BottomBarButton.MUTE), SmsPrefs.of(shared).bottomButtons)
    }

    @Test
    fun smsBarIsDecoupledFromTheBlueBar() {
        // Two prefs, two sets: hiding a toggle on one bar leaves the other.
        val shared = FakeSharedPreferences()
        SmsPrefs.of(shared).bottomButtons = setOf(BottomBarButton.MUTE)
        BluePrefs.of(shared).bottomButtons = setOf(BottomBarButton.HANDS_FREE)
        assertEquals(setOf(BottomBarButton.MUTE), SmsPrefs.of(shared).bottomButtons)
        assertEquals(setOf(BottomBarButton.HANDS_FREE), BluePrefs.of(shared).bottomButtons)
    }

    @Test
    fun textPromptVisibleDefaultsOnAndPersists() {
        val shared = FakeSharedPreferences()
        assertTrue(SmsPrefs.of(shared).textPromptVisible)
        SmsPrefs.of(shared).textPromptVisible = false
        assertFalse(SmsPrefs.of(shared).textPromptVisible)
    }

    @Test
    fun sessionEndedAtDefaultsZeroAndPersists() {
        val shared = FakeSharedPreferences()
        assertEquals(0L, SmsPrefs.of(shared).sessionEndedAt)
        SmsPrefs.of(shared).sessionEndedAt = 1_700_000L
        assertEquals(1_700_000L, SmsPrefs.of(shared).sessionEndedAt)
    }

    @Test
    fun ttsLanguageDefaultsAutoAndNormalizes() {
        val shared = FakeSharedPreferences()
        assertEquals("", SmsPrefs.of(shared).ttsLanguage)
        SmsPrefs.of(shared).ttsLanguage = " ES "
        assertEquals("es", SmsPrefs.of(shared).ttsLanguage)
        SmsPrefs.of(shared).ttsLanguage = ""
        assertEquals("", SmsPrefs.of(shared).ttsLanguage)
    }
}

class SmsReplyLangTest {

    @Test
    fun wireLngWinsOverDetectionAndDefaults() {
        // An explicit per-message `__hdr lng=` outranks both guesses and picks.
        assertEquals("es", SmsHub.replyLang(mapOf("lng" to "es"), "fr", "fr", emptyList(), "en-US"))
    }

    @Test
    fun detectedLanguageWinsOverThePickedDefault() {
        assertEquals("es", SmsHub.replyLang(emptyMap(), "es", "fr", listOf("en-US"), "en-US"))
    }

    @Test
    fun pickedLanguageAppliesWhenDetectionFails() {
        assertEquals("fr", SmsHub.replyLang(emptyMap(), null, "fr", listOf("en-US"), "en-US"))
    }

    @Test
    fun autoFallsBackToTheTakeLanguages() {
        assertEquals("en", SmsHub.replyLang(emptyMap(), null, "", listOf("en-US"), "es-AR"))
        assertEquals("es", SmsHub.replyLang(emptyMap(), null, "", emptyList(), "es-AR"))
    }

    @Test
    fun regionAndScriptTagsNormalizeToIso639() {
        assertEquals("es", SmsHub.replyLang(mapOf("lng" to "es-AR"), null, "", emptyList(), "en-US"))
        assertEquals("es", SmsHub.replyLang(emptyMap(), "es-AR", "", emptyList(), "en-US"))
        assertEquals("zh", SmsHub.replyLang(emptyMap(), "zh-Latn", "", emptyList(), "en-US"))
        assertEquals("es", SmsHub.replyLang(emptyMap(), null, "es-AR", emptyList(), "en-US"))
    }
}

class SmsLangDetectTest {

    @Test
    fun topPicksTheMostConfidentTag() {
        assertEquals("es", SmsLangDetect.top(listOf("en" to 0.9f, "es" to 0.95f)))
    }

    @Test
    fun undAndWeakGuessesYieldNull() {
        assertNull(SmsLangDetect.top(listOf("und" to 0.9f)))
        assertNull(SmsLangDetect.top(listOf("en" to SmsLangDetect.CONFIDENCE_FLOOR - 0.01f)))
        assertNull(SmsLangDetect.top(emptyList()))
    }

    @Test
    fun confidenceFloorIsInclusive() {
        assertEquals("es", SmsLangDetect.top(listOf("es" to SmsLangDetect.CONFIDENCE_FLOOR)))
    }

    @Test
    fun blankTextYieldsNullWithoutTouchingMlKit() = runBlocking {
        assertNull(SmsLangDetect.detect("   "))
    }

    @Test
    fun overrideSeamAnswersWithoutMlKit() = runBlocking {
        SmsLangDetect.overrideDetect = { "es" }
        try {
            assertEquals("es", SmsLangDetect.detect("whatever"))
        } finally {
            SmsLangDetect.overrideDetect = null
        }
    }
}

class SmsSimTest {

    @Test
    fun resolveKeepsAnActivePick() {
        assertEquals(5, SmsSim.resolve(5, listOf(3, 5)))
    }

    @Test
    fun resolveUnsetStaysDefault() {
        assertEquals(
            SmsSim.DEFAULT_SUBSCRIPTION_ID,
            SmsSim.resolve(SmsSim.DEFAULT_SUBSCRIPTION_ID, listOf(1, 2)),
        )
    }

    @Test
    fun resolveStalePickFallsBackToDefault() {
        // A SIM pulled since the pick — and the no-permission case (empty list).
        assertEquals(SmsSim.DEFAULT_SUBSCRIPTION_ID, SmsSim.resolve(9, listOf(1, 2)))
        assertEquals(SmsSim.DEFAULT_SUBSCRIPTION_ID, SmsSim.resolve(9, emptyList()))
    }

    @Test
    fun selectPersistsAResolvedPick() {
        val prefs = SmsPrefs.of(FakeSharedPreferences())
        assertEquals(5, SmsSim.select(prefs, 5, listOf(3, 5)))
        assertEquals(5, prefs.subscriptionId)
    }

    @Test
    fun selectResetsAStalePick() {
        // Both pickers persist the resolved id, so a stale pick lands as
        // the platform default — the same value a "Default SIM" pick writes.
        val prefs = SmsPrefs.of(FakeSharedPreferences())
        assertEquals(
            SmsSim.DEFAULT_SUBSCRIPTION_ID,
            SmsSim.select(prefs, 9, listOf(1, 2)),
        )
        assertEquals(SmsSim.DEFAULT_SUBSCRIPTION_ID, prefs.subscriptionId)
        assertEquals(
            SmsSim.DEFAULT_SUBSCRIPTION_ID,
            SmsSim.select(prefs, SmsSim.DEFAULT_SUBSCRIPTION_ID, listOf(1, 2)),
        )
        assertEquals(SmsSim.DEFAULT_SUBSCRIPTION_ID, prefs.subscriptionId)
    }

    @Test
    fun labelPrefersCarrierAndNumber() {
        assertEquals("Movistar · +54911555", SmsSim.label("Movistar", "+54911555", 0))
        assertEquals("Movistar · +54911555", SmsSim.label(" Movistar ", " +54911555 ", 0))
    }

    @Test
    fun labelFallsBackToCarrierSlotThenSlot() {
        assertEquals("Movistar · SIM 2", SmsSim.label("Movistar", "", 1))
        assertEquals("SIM 1 · +54911555", SmsSim.label("", "+54911555", 0))
        assertEquals("SIM 1", SmsSim.label(null, null, 0))
        assertEquals("Movistar", SmsSim.label("Movistar", null, -1))
    }
}
