package com.bluesmart.recorder.sms

/**
 * Standard concatenated-SMS reassembly.
 *
 * A long SMS travels as several physical messages, each delivered as its
 * own `SMS_RECEIVED` broadcast (or several PDUs in one). Every part
 * carries a user-data header naming the concatenation reference, the
 * total part count and this part's 1-based sequence number — the public
 * API does not expose them, so [SmsPdu.concatInfo] parses the TP-UDH out
 * of the raw PDU and the parts are buffered here until the set is
 * complete, then joined in order.
 */
object SmsReassembler {

    /** (sender, ref) → seq → body. */
    private val pending = LinkedHashMap<String, MutableMap<Int, String>>()
    private val totals = HashMap<String, Int>()

    /**
     * Adds one part; returns the joined body once [total] parts have
     * arrived (or right away for a single-part message — call only when
     * [SmsPdu.concatInfo] found a header, plain singles skip this).
     */
    @Synchronized
    fun add(sender: String, ref: Int, seq: Int, total: Int, body: String): String? {
        if (total <= 1) return body
        val key = "$sender|$ref"
        if (!totals.containsKey(key)) {
            while (pending.size >= MAX_BUFFERS) {
                val oldest = pending.keys.first()
                pending.remove(oldest)
                totals.remove(oldest)
            }
            totals[key] = total
        }
        val parts = pending.getOrPut(key) { sortedMapOf() }
        parts[seq] = body
        if (parts.size < totals.getValue(key)) return null
        pending.remove(key)
        totals.remove(key)
        return parts.entries.sortedBy { it.key }.joinToString("") { it.value }
    }

    @Synchronized
    fun reset() {
        pending.clear()
        totals.clear()
    }

    private const val MAX_BUFFERS = 32
}

/**
 * The concatenation info of one SMS part, parsed from the raw PDU:
 * [ref] groups the parts of one message, [seq] is the 1-based position
 * and [total] the part count. Null when the PDU carries no user-data
 * header (a single-part message) or is not a GSM SMS-DELIVER.
 */
data class SmsConcat(val ref: Int, val seq: Int, val total: Int)

object SmsPdu {

    /** TP-UDHI: the user data starts with a header (first octet bit 6). */
    private const val TP_UDHI = 0x40
    /** TP-MTI mask (first octet bits 1-0): 0 = SMS-DELIVER. */
    private const val TP_MTI = 0x03
    private const val MTI_DELIVER = 0x00
    /** Plausibility bound for the SMSC length byte of a prefixed PDU. */
    private const val MAX_SMSC_LEN = 20
    private const val IEI_CONCAT_8 = 0x00
    private const val IEI_CONCAT_16 = 0x08

    /**
     * [pdu] is the SMS-DELIVER PDU (`SmsMessage.getPdu()`); [userData]
     * is `SmsMessage.getUserData()`.
     *
     * The UDH that carries the concat IEI is the head of the TP-UD —
     * but stacks disagree on where it survives: some keep it inside
     * [userData], some strip it there and leave it only in the raw PDU
     * (confirmed on-device: a MediaTek RIL stack returned the TP-UD
     * minus its header), and the PDU itself may or may not be
     * SMSC-prefixed. When the PDU's first octet shows UDHI, the raw
     * TP-UD inside [pdu] is authoritative; otherwise a well-formed UDH
     * at the start of [userData] is accepted anyway — a real text body
     * can't plausibly open with one.
     */
    fun concatInfo(pdu: ByteArray?, userData: ByteArray?): SmsConcat? {
        if (pdu == null || userData == null || pdu.isEmpty() || userData.isEmpty()) return null
        return try {
            val tpdu = tpduOffset(pdu)
            if (tpdu >= 0 && pdu[tpdu].toInt() and TP_UDHI != 0) {
                val ud = tpUserDataOffset(pdu, tpdu)
                if (ud >= 0) {
                    parseConcat(pdu, ud, strict = false)?.let { return it }
                }
            }
            // No usable UDH inside the PDU: accept a well-formed UDH
            // at the start of the user data only — strict mode.
            parseConcat(userData, 0, strict = true)
        } catch (_: Exception) {
            null
        }
    }

    /**
     * Index of the SMS-DELIVER first octet inside [pdu], or -1. Most
     * stacks hand back the SMSC-prefixed PDU (first octet at
     * `1 + pdu[0]`); some return the bare TPDU (`pdu[0]` itself).
     */
    private fun tpduOffset(pdu: ByteArray): Int {
        val smscLen = pdu[0].toInt() and 0xFF
        if (smscLen <= MAX_SMSC_LEN) {
            val i = 1 + smscLen
            if (i < pdu.size && isDeliver(pdu[i])) return i
        }
        return if (isDeliver(pdu[0])) 0 else -1
    }

    private fun isDeliver(octet: Byte): Boolean =
        octet.toInt() and TP_MTI == MTI_DELIVER

    /**
     * Index of the TP-UD inside [pdu], [tpdu] being the first-octet
     * index: skips TP-OA, TP-PID, TP-DCS and TP-SCTS, then verifies the
     * declared TP-UDL fits inside the PDU. -1 when the structure does
     * not parse.
     */
    private fun tpUserDataOffset(pdu: ByteArray, tpdu: Int): Int {
        var i = tpdu + 1
        if (i >= pdu.size) return -1
        val oaLen = pdu[i].toInt() and 0xFF
        i += 2 + (oaLen + 1) / 2 // TP-OA: length + type + digit bytes
        if (i + 10 > pdu.size) return -1 // TP-PID + TP-DCS + TP-SCTS + TP-UDL
        val dcs = pdu[i + 1].toInt() and 0xFF
        val udl = pdu[i + 9].toInt() and 0xFF
        i += 10
        // TP-UDL counts septets for the GSM-7 default alphabet
        // (data-coding bits 3-2 clear), octets for 8-bit/UCS-2.
        val udBytes = if (dcs and 0x0C == 0) (udl * 7 + 7) / 8 else udl
        return if (i + udBytes <= pdu.size) i else -1
    }

    /**
     * Scans the UDH at `buf[off]` for a concatenation IEI. In [strict]
     * mode — the heuristic used for [userData], where the UDH's
     * presence is not vouched by a UDHI flag — the IEIs must fill the
     * header exactly and the concat values must be sane, so a text
     * body that merely resembles a UDH is rejected.
     */
    private fun parseConcat(buf: ByteArray, off: Int, strict: Boolean): SmsConcat? {
        if (off >= buf.size) return null
        val udhl = buf[off].toInt() and 0xFF
        val end = off + 1 + udhl
        if (end > buf.size) return null
        var concat: SmsConcat? = null
        var i = off + 1
        while (i + 1 < end) {
            val iei = buf[i].toInt() and 0xFF
            val iedl = buf[i + 1].toInt() and 0xFF
            if (i + 2 + iedl > end) return null
            if (concat == null) {
                when {
                    iei == IEI_CONCAT_8 && iedl == 3 -> concat = SmsConcat(
                        ref = buf[i + 2].toInt() and 0xFF,
                        total = buf[i + 3].toInt() and 0xFF,
                        seq = buf[i + 4].toInt() and 0xFF,
                    )
                    iei == IEI_CONCAT_16 && iedl == 4 -> concat = SmsConcat(
                        ref = ((buf[i + 2].toInt() and 0xFF) shl 8) or
                            (buf[i + 3].toInt() and 0xFF),
                        total = buf[i + 4].toInt() and 0xFF,
                        seq = buf[i + 5].toInt() and 0xFF,
                    )
                }
            }
            i += 2 + iedl
        }
        if (strict) {
            if (i != end || concat == null) return null
            if (concat.total < 2 || concat.seq < 1 || concat.seq > concat.total) return null
        }
        return concat
    }
}
