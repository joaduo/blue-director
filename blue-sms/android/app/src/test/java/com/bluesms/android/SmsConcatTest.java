package com.bluesms.android;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNull;

import org.junit.Test;

public class SmsConcatTest {

    /** A minimal SMS-DELIVER PDU: zero-length SMSC, then the first octet. */
    private static byte[] pdu(boolean udhi) {
        return new byte[]{0, (byte) (udhi ? 0x44 : 0x04), 0, 0};
    }

    private static byte[] concat8ud(int ref, int total, int seq) {
        return new byte[]{5, 0, 3, (byte) ref, (byte) total, (byte) seq,
                'h', 'i'};
    }

    private static byte[] concat16ud(int ref, int total, int seq) {
        return new byte[]{6, 0x08, 4, (byte) (ref >> 8), (byte) ref,
                (byte) total, (byte) seq, 'x'};
    }

    /**
     * An SMS-DELIVER TPDU of a UCS-2 message part (a synthetic
     * sender) without the SMSC prefix — pdu[0] already is the
     * first octet, the layout some stacks return from
     * {@code SmsMessage.getPdu()}.
     */
    private static byte[] bareTpdu(byte firstOctet, byte[] userData) {
        byte[] head = {
                firstOctet,
                0x0B, (byte) 0x91,
                0x20, 0x16, 0x55, 0x15, 0x32, (byte) 0xF4,
                0x00,
                0x08,
                0x62, 0x12, 0x12, 0x15, 0x30, 0x00, 0x00,
                (byte) userData.length,
        };
        byte[] tpdu = new byte[head.length + userData.length];
        System.arraycopy(head, 0, tpdu, 0, head.length);
        System.arraycopy(userData, 0, tpdu, head.length, userData.length);
        return tpdu;
    }

    private static byte[] bareTpdu(byte firstOctet) {
        return bareTpdu(firstOctet, concat8ud(0x26, 3, 2));
    }

    private static byte[] hex(String s) {
        byte[] out = new byte[s.length() / 2];
        for (int i = 0; i < out.length; i++) {
            out[i] = (byte) Integer.parseInt(
                    s.substring(i * 2, i * 2 + 2), 16);
        }
        return out;
    }

    /**
     * A synthetic fixture shaped like a real MediaTek RIL capture:
     * part 1/2 of a GSM-7 concat SMS — SMSC-prefixed, UDH (ref 0x2A)
     * inside the PDU's own TP-UD, while {@code getUserData()}
     * returned the payload with the UDH already stripped. The body
     * tail past the capture is zero padding: the parser never reads
     * it.
     */
    private static byte[] capturedPdu1() {
        byte[] head = hex(
                "07914519010000f0440ba12016551532f4000062212191213329a0"
                        + "0500032a020182f17a1a640f83de74f91bd42ebbe7");
        byte[] pdu = new byte[167];
        System.arraycopy(head, 0, pdu, 0, head.length);
        return pdu;
    }

    /** Same capture, part 2/2 (ref 0x2A, seq 2). */
    private static byte[] capturedPdu2() {
        byte[] head = hex(
                "07914519010000f0440ba12016551532f400006221219121542936"
                        + "0500032a0202deeeb09bfc0689d36537a8ec0695e7");
        byte[] pdu = new byte[75];
        System.arraycopy(head, 0, pdu, 0, head.length);
        return pdu;
    }

    // ---------------------------------------------------------- parser

    @Test
    public void noUdhiAndNoUdhMeansNoConcat() {
        // No UDHI evidence and a body that is not a valid UDH → single.
        assertNull(SmsConcat.concatInfo(pdu(false), "hola".getBytes()));
        assertNull(SmsConcat.concatInfo(pdu(true), new byte[0]));
        assertNull(SmsConcat.concatInfo(null, concat8ud(7, 2, 1)));
        assertNull(SmsConcat.concatInfo(pdu(true), null));
        assertNull(SmsConcat.concatInfo(new byte[0], concat8ud(7, 2, 1)));
    }

    @Test
    public void concat8ParsesRefTotalSeq() {
        SmsConcat.Info info =
                SmsConcat.concatInfo(pdu(true), concat8ud(0x2A, 3, 2));
        assertEquals(0x2A, info.ref);
        assertEquals(3, info.total);
        assertEquals(2, info.seq);
    }

    @Test
    public void concat16ParsesWideRef() {
        SmsConcat.Info info =
                SmsConcat.concatInfo(pdu(true), concat16ud(0x1234, 2, 1));
        assertEquals(0x1234, info.ref);
        assertEquals(2, info.total);
        assertEquals(1, info.seq);
    }

    @Test
    public void otherIeiIsSkipped() {
        // UDH: app-port IEI (0x05, 4 data bytes) then concat-8.
        byte[] ud = {11, 0x05, 4, 0, 1, 2, 3, 0, 3, 7, 2, 1, 'x'};
        SmsConcat.Info info = SmsConcat.concatInfo(pdu(true), ud);
        assertEquals(7, info.ref);
        assertEquals(2, info.total);
        assertEquals(1, info.seq);
    }

    @Test
    public void bareTpduWithoutSmscPrefixParses() {
        // The layout behind the BlueSmart multipart bug: pdu[0] is the
        // SMS-DELIVER first octet, not an SMSC length byte.
        SmsConcat.Info info = SmsConcat.concatInfo(
                bareTpdu((byte) 0x44), concat8ud(0x26, 3, 2));
        assertEquals(0x26, info.ref);
        assertEquals(3, info.total);
        assertEquals(2, info.seq);
    }

    @Test
    public void smscPrefixedTpduParsesTheSame() {
        byte[] smsc = {7, (byte) 0x91, (byte) 0x97, 0x71, 0x10, 0x50,
                0x50, 0x00};
        byte[] tpdu = bareTpdu((byte) 0x44);
        byte[] prefixed = new byte[smsc.length + tpdu.length];
        System.arraycopy(smsc, 0, prefixed, 0, smsc.length);
        System.arraycopy(tpdu, 0, prefixed, smsc.length, tpdu.length);
        SmsConcat.Info info =
                SmsConcat.concatInfo(prefixed, concat8ud(0x26, 3, 2));
        assertEquals(0x26, info.ref);
        assertEquals(3, info.total);
        assertEquals(2, info.seq);
    }

    @Test
    public void wellFormedUdhIsAcceptedWithoutUdhi() {
        // Last-resort heuristic: no first-octet location shows UDHI,
        // but the user data opens with a valid concat UDH.
        SmsConcat.Info info = SmsConcat.concatInfo(
                new byte[]{0x7B}, concat8ud(7, 2, 1));
        assertEquals(7, info.ref);
        assertEquals(2, info.total);
        assertEquals(1, info.seq);
        info = SmsConcat.concatInfo(pdu(false), concat8ud(7, 2, 1));
        assertEquals(7, info.ref);
        assertEquals(2, info.total);
        assertEquals(1, info.seq);
    }

    @Test
    public void capturedPduFindsUdhInsideTheRawPdu() {
        // The on-device failure: a well-formed SMSC-prefixed PDU whose
        // TP-UDH lived only in the raw PDU — getUserData() had already
        // stripped it, so every part was delivered as a single.
        SmsConcat.Info info = SmsConcat.concatInfo(
                capturedPdu1(), hex("82f17a1a640f83de74f91bd42ebbe761"));
        assertEquals(0x2A, info.ref);
        assertEquals(2, info.total);
        assertEquals(1, info.seq);
        info = SmsConcat.concatInfo(
                capturedPdu2(), hex("deeeb09bfc0689d36537a8ec0695e7f4"));
        assertEquals(0x2A, info.ref);
        assertEquals(2, info.total);
        assertEquals(2, info.seq);
    }

    @Test
    public void userDataHeuristicRejectsImpreciseUdh() {
        byte[] oddPdu = {0x7B}; // no UDHI evidence → strict mode
        // One stray byte inside the declared UDHL is malformed.
        assertNull(SmsConcat.concatInfo(oddPdu,
                new byte[]{6, 0, 3, 7, 2, 1, (byte) 0xFF, 'x'}));
        // Sane-looking but nonsense concat values are rejected too.
        assertNull(SmsConcat.concatInfo(oddPdu, concat8ud(7, 1, 1)));
        assertNull(SmsConcat.concatInfo(oddPdu, concat8ud(7, 2, 3)));
    }

    @Test
    public void pduUdhToleratesStrayByteWhenUdhiSet() {
        // The UDHI flag vouches for the header inside the PDU itself:
        // a stray byte inside UDHL does not void the concat IEI.
        byte[] sloppyUd = {6, 0, 3, 7, 2, 1, (byte) 0xFF, 'x'};
        SmsConcat.Info info = SmsConcat.concatInfo(
                bareTpdu((byte) 0x44, sloppyUd), "texto".getBytes());
        assertEquals(7, info.ref);
        assertEquals(2, info.total);
        assertEquals(1, info.seq);
    }

    @Test
    public void malformedUdhReturnsNull() {
        // UDHL runs past the user data.
        assertNull(SmsConcat.concatInfo(pdu(true),
                new byte[]{9, 0, 3, 1}));
        // IEI data length runs past the header end.
        assertNull(SmsConcat.concatInfo(pdu(true),
                new byte[]{5, 0, 7, 1, 2}));
        // UDHL of 0: header bit set but nothing to parse.
        assertNull(SmsConcat.concatInfo(pdu(true),
                new byte[]{0, 'x'}));
        // Concat IEI with the wrong data length is not a concat header.
        assertNull(SmsConcat.concatInfo(pdu(true),
                new byte[]{4, 0, 2, 1, 2, 'x'}));
        // A UDH with no concat IEI is a single part.
        assertNull(SmsConcat.concatInfo(pdu(true),
                new byte[]{5, 0x05, 3, 1, 2, 3, 'x'}));
    }

    // ------------------------------------------------------ reassembly

    @Test
    public void singlePartReturnsImmediately() {
        SmsConcat.Result r = new SmsConcat.Reassembler()
                .add("+1", -1, 1, 1, 1, "hello", 5L);
        assertEquals("hello", r.body);
        assertEquals(5L, r.timestamp);
    }

    @Test
    public void outOfOrderPartsJoinOnCompletion() {
        SmsConcat.Reassembler r = new SmsConcat.Reassembler();
        assertNull(r.add("+1", -1, 9, 2, 3, "B", 20));
        assertNull(r.add("+1", -1, 9, 3, 3, "C", 30));
        SmsConcat.Result done = r.add("+1", -1, 9, 1, 3, "A", 10);
        assertEquals("ABC", done.body);
        // The enqueued message keeps the first part's timestamp.
        assertEquals(10L, done.timestamp);
    }

    @Test
    public void differentSendersAndRefsStaySeparate() {
        SmsConcat.Reassembler r = new SmsConcat.Reassembler();
        assertNull(r.add("+1", -1, 9, 1, 2, "A1", 1));
        assertNull(r.add("+2", -1, 9, 1, 2, "B1", 2));
        assertNull(r.add("+1", -1, 8, 1, 2, "C1", 3));
        assertEquals("A1A2", r.add("+1", -1, 9, 2, 2, "A2", 4).body);
        assertEquals("B1B2", r.add("+2", -1, 9, 2, 2, "B2", 5).body);
        assertEquals("C1C2", r.add("+1", -1, 8, 2, 2, "C2", 6).body);
    }

    @Test
    public void differentSimsStaySeparate() {
        SmsConcat.Reassembler r = new SmsConcat.Reassembler();
        assertNull(r.add("+1", 1, 9, 1, 2, "A1", 1));
        assertNull(r.add("+1", 2, 9, 1, 2, "B1", 2));
        assertEquals("A1A2", r.add("+1", 1, 9, 2, 2, "A2", 3).body);
        assertEquals("B1B2", r.add("+1", 2, 9, 2, 2, "B2", 4).body);
    }

    @Test
    public void duplicateSeqDoesNotCountTwice() {
        SmsConcat.Reassembler r = new SmsConcat.Reassembler();
        assertNull(r.add("+1", -1, 9, 1, 3, "A", 10));
        assertNull(r.add("+1", -1, 9, 1, 3, "A'", 11));
        assertNull(r.add("+1", -1, 9, 2, 3, "B", 20));
        assertEquals("A'BC", r.add("+1", -1, 9, 3, 3, "C", 30).body);
    }

    @Test
    public void bufferCapEvictsOldest() {
        SmsConcat.Reassembler r = new SmsConcat.Reassembler();
        // Fill all 32 buffers, then open a 33rd — "+0" is evicted.
        for (int k = 0; k < 32; k++) {
            assertNull(r.add("+" + k, -1, k, 1, 2, "a" + k, k));
        }
        assertNull(r.add("+32", -1, 32, 1, 2, "a32", 32));
        // Completing an evicted key starts a fresh, incomplete buffer —
        // which in turn evicts "+1"; a surviving buffer still completes.
        assertNull(r.add("+0", -1, 0, 2, 2, "b0", 100));
        assertNull(r.add("+1", -1, 1, 2, 2, "b1", 101));
        assertEquals("a31b31",
                r.add("+31", -1, 31, 2, 2, "b31", 131).body);
    }
}
