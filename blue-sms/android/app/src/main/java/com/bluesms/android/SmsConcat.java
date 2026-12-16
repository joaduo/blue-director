package com.bluesms.android;

import java.util.LinkedHashMap;
import java.util.Map;
import java.util.TreeMap;

/**
 * Standard concatenated-SMS support: TP-UDH parsing plus the
 * cross-broadcast reassembly buffer. Mirrors BlueSmart's
 * SmsPdu.concatInfo + SmsReassembler.
 *
 * A long SMS travels as several physical messages, each delivered as
 * its own SMS_RECEIVED broadcast (or several PDUs in one). Every part
 * carries a user-data header naming the concatenation reference, the
 * total part count and this part's 1-based sequence number — the
 * public SmsMessage API does not expose them, so {@link #concatInfo}
 * parses the TP-UDH out of the raw PDU and parts are buffered in a
 * {@link Reassembler} until the set is complete, then joined in order.
 */
public final class SmsConcat {

    private SmsConcat() {}

    /**
     * The concatenation info of one SMS part, parsed from the raw PDU:
     * {@link #ref} groups the parts of one message, {@link #seq} is the
     * 1-based position and {@link #total} the part count.
     */
    public static final class Info {
        public final int ref;
        public final int seq;
        public final int total;

        Info(int ref, int seq, int total) {
            this.ref = ref;
            this.seq = seq;
            this.total = total;
        }
    }

    /** A completed message: the joined body plus the first part's
     * (lowest sequence number) timestamp. */
    public static final class Result {
        public final String body;
        public final long timestamp;

        Result(String body, long timestamp) {
            this.body = body;
            this.timestamp = timestamp;
        }
    }

    /** TP-UDHI: the user data starts with a header (first octet bit 6). */
    private static final int TP_UDHI = 0x40;
    /** TP-MTI mask (first octet bits 1-0): 0 = SMS-DELIVER. */
    private static final int TP_MTI = 0x03;
    private static final int MTI_DELIVER = 0x00;
    /** Plausibility bound for the SMSC length byte of a prefixed PDU. */
    private static final int MAX_SMSC_LEN = 20;
    private static final int IEI_CONCAT_8 = 0x00;
    private static final int IEI_CONCAT_16 = 0x08;

    /**
     * {@code pdu} is the SMS-DELIVER PDU ({@code SmsMessage.getPdu()});
     * {@code userData} is {@code SmsMessage.getUserData()}. Returns
     * null when the PDU carries no concatenation header (a single-part
     * message or a malformed header) or is not a GSM SMS-DELIVER.
     *
     * The UDH that carries the concat IEI is the head of the TP-UD —
     * but stacks disagree on where it survives: some keep it inside
     * {@code userData}, some strip it there and leave it only in the
     * raw PDU (confirmed on-device: a MediaTek-based stack returned
     * the TP-UD minus its header), and the PDU itself may or may not
     * be SMSC-prefixed. When the PDU's first octet shows UDHI, the
     * raw TP-UD inside {@code pdu} is authoritative; otherwise a
     * well-formed UDH at the start of {@code userData} is accepted
     * anyway — a real text body can't plausibly open with one.
     */
    public static Info concatInfo(byte[] pdu, byte[] userData) {
        if (pdu == null || userData == null
                || pdu.length == 0 || userData.length == 0) {
            return null;
        }
        try {
            int tpdu = tpduOffset(pdu);
            if (tpdu >= 0 && (pdu[tpdu] & TP_UDHI) != 0) {
                int ud = tpUserDataOffset(pdu, tpdu);
                if (ud >= 0) {
                    Info info = parseConcat(pdu, ud, false);
                    if (info != null) return info;
                }
            }
            // No usable UDH inside the PDU: accept a well-formed UDH
            // at the start of the user data only — strict mode.
            return parseConcat(userData, 0, true);
        } catch (Exception e) {
            return null;
        }
    }

    /**
     * Index of the SMS-DELIVER first octet inside {@code pdu}, or -1.
     * Most stacks hand back the SMSC-prefixed PDU (first octet at
     * {@code 1 + pdu[0]}); some return the bare TPDU ({@code pdu[0]}
     * itself).
     */
    private static int tpduOffset(byte[] pdu) {
        int smscLen = pdu[0] & 0xFF;
        if (smscLen <= MAX_SMSC_LEN) {
            int i = 1 + smscLen;
            if (i < pdu.length && isDeliver(pdu[i])) return i;
        }
        return isDeliver(pdu[0]) ? 0 : -1;
    }

    private static boolean isDeliver(byte octet) {
        return (octet & TP_MTI) == MTI_DELIVER;
    }

    /**
     * Index of the TP-UD inside {@code pdu}, {@code tpdu} being the
     * first-octet index: skips TP-OA, TP-PID, TP-DCS and TP-SCTS, then
     * verifies the declared TP-UDL fits inside the PDU. -1 when the
     * structure does not parse.
     */
    private static int tpUserDataOffset(byte[] pdu, int tpdu) {
        int i = tpdu + 1;
        if (i >= pdu.length) return -1;
        int oaLen = pdu[i] & 0xFF;
        i += 2 + (oaLen + 1) / 2; // TP-OA: length + type + digit bytes
        if (i + 10 > pdu.length) return -1; // PID + DCS + SCTS + UDL
        int dcs = pdu[i + 1] & 0xFF;
        int udl = pdu[i + 9] & 0xFF;
        i += 10;
        // TP-UDL counts septets for the GSM-7 default alphabet
        // (data-coding bits 3-2 clear), octets for 8-bit/UCS-2.
        int udBytes = (dcs & 0x0C) == 0 ? (udl * 7 + 7) / 8 : udl;
        return i + udBytes <= pdu.length ? i : -1;
    }

    /**
     * Scans the UDH at {@code buf[off]} for a concatenation IEI. In
     * {@code strict} mode — the heuristic used for {@code userData},
     * where the UDH's presence is not vouched by a UDHI flag — the
     * IEIs must fill the header exactly and the concat values must be
     * sane, so a text body that merely resembles a UDH is rejected.
     */
    private static Info parseConcat(byte[] buf, int off, boolean strict) {
        if (off >= buf.length) return null;
        int udhl = buf[off] & 0xFF;
        int end = off + 1 + udhl;
        if (end > buf.length) return null;
        Info concat = null;
        int i = off + 1;
        while (i + 1 < end) {
            int iei = buf[i] & 0xFF;
            int iedl = buf[i + 1] & 0xFF;
            if (i + 2 + iedl > end) return null;
            if (concat == null) {
                if (iei == IEI_CONCAT_8 && iedl == 3) {
                    concat = new Info(
                            buf[i + 2] & 0xFF,
                            buf[i + 4] & 0xFF,
                            buf[i + 3] & 0xFF);
                } else if (iei == IEI_CONCAT_16 && iedl == 4) {
                    concat = new Info(
                            ((buf[i + 2] & 0xFF) << 8)
                                    | (buf[i + 3] & 0xFF),
                            buf[i + 5] & 0xFF,
                            buf[i + 4] & 0xFF);
                }
            }
            i += 2 + iedl;
        }
        if (strict) {
            if (i != end || concat == null) return null;
            if (concat.total < 2 || concat.seq < 1
                    || concat.seq > concat.total) {
                return null;
            }
        }
        return concat;
    }

    /**
     * Buffered parts keyed by (sender, sim, ref) until a set completes.
     * Parts of one concatenated SMS normally arrive as separate
     * broadcasts, so the instance must outlive any single receiver —
     * keep it static. Thread-safe; bounded: the oldest buffer is
     * evicted when a new key would exceed {@link #MAX_BUFFERS}.
     */
    public static final class Reassembler {

        private static final int MAX_BUFFERS = 32;

        /** (sender|sim|ref) → seq → part, insertion-ordered for eviction. */
        private final LinkedHashMap<String, TreeMap<Integer, Part>> pending =
                new LinkedHashMap<>();
        private final Map<String, Integer> totals = new LinkedHashMap<>();

        /**
         * Adds one part; returns the joined body once {@code total}
         * parts have arrived (or right away for a single-part
         * message — call only when {@link #concatInfo} found a header,
         * plain singles skip this).
         */
        public synchronized Result add(String sender, int sim, int ref,
                                       int seq, int total, String body,
                                       long timestamp) {
            if (total <= 1) return new Result(body, timestamp);
            String key = sender + "|" + sim + "|" + ref;
            if (!totals.containsKey(key)) {
                while (pending.size() >= MAX_BUFFERS) {
                    String oldest = pending.keySet().iterator().next();
                    pending.remove(oldest);
                    totals.remove(oldest);
                }
                totals.put(key, total);
            }
            TreeMap<Integer, Part> parts = pending.get(key);
            if (parts == null) {
                parts = new TreeMap<>();
                pending.put(key, parts);
            }
            parts.put(seq, new Part(body, timestamp));
            if (parts.size() < totals.get(key)) return null;
            pending.remove(key);
            totals.remove(key);
            StringBuilder joined = new StringBuilder();
            for (Part p : parts.values()) joined.append(p.body);
            return new Result(joined.toString(),
                    parts.firstEntry().getValue().timestamp);
        }

        private static final class Part {
            final String body;
            final long timestamp;

            Part(String body, long timestamp) {
                this.body = body;
                this.timestamp = timestamp;
            }
        }
    }
}
