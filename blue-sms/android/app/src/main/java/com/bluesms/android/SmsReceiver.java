package com.bluesms.android;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Bundle;
import android.telephony.SmsMessage;

import java.nio.charset.Charset;

/**
 * SMS_RECEIVED broadcast receiver. Every inbound SMS is logged at debug
 * with full detail (raw sender string, timestamp, payload, PDU count) —
 * this is how we learn the real sender-number format on the target
 * handset/carrier. Senders matching the client-pushed allowlist are
 * wrapped as sms_in and pushed upstream; everything else just lands in
 * the inbox.
 */
public class SmsReceiver extends BroadcastReceiver {

    // Manifest receivers are instantiated per broadcast — the part
    // buffer must be static to survive across them.
    private static final SmsConcat.Reassembler reassembler =
            new SmsConcat.Reassembler();
    private static final Charset UTF8 = Charset.forName("UTF-8");

    @Override
    public void onReceive(Context ctx, Intent intent) {
        AppLog.init(ctx);
        Allowlist.init(ctx);

        Bundle bundle = intent.getExtras();
        if (bundle == null) return;
        Object[] pdus = (Object[]) bundle.get("pdus");
        if (pdus == null || pdus.length == 0) return;

        int sim = simFromBundle(bundle);
        int concatParts = 0;
        StringBuilder body = new StringBuilder();
        String sender = null;
        long ts = System.currentTimeMillis();
        for (Object pdu : pdus) {
            SmsMessage msg = SmsMessage.createFromPdu((byte[]) pdu);
            if (msg == null) continue;
            if (sender == null) {
                sender = msg.getOriginatingAddress();
                ts = msg.getTimestampMillis();
            }
            String part = msg.getMessageBody();
            if (part == null) continue;
            SmsConcat.Info info =
                    SmsConcat.concatInfo(msg.getPdu(), msg.getUserData());
            if (info == null) {
                // PDU layout varies by stack (SMSC-prefixed vs bare
                // TPDU) — dump the head bytes so a reassembly miss can
                // be diagnosed from the log.
                AppLog.d("sms no concat header: pdu="
                        + hexHead(msg.getPdu(), 64)
                        + " ud=" + hexHead(msg.getUserData(), 16));
                body.append(part);
                continue;
            }
            concatParts++;
            String from = msg.getOriginatingAddress() != null
                    ? msg.getOriginatingAddress() : sender;
            SmsConcat.Result done = reassembler.add(
                    from, sim, info.ref, info.seq, info.total, part,
                    msg.getTimestampMillis());
            if (done == null) {
                AppLog.d("sms part " + info.seq + "/" + info.total
                        + " buffered: sender=" + from
                        + " ref=" + info.ref + " sim=" + sim);
            } else {
                AppLog.d("sms reassembled: sender=" + from
                        + " parts=" + info.total
                        + " body=" + done.body);
                deliver(ctx, from, done.body, done.timestamp, sim);
            }
        }
        if (sender == null) return;

        AppLog.d("sms received: sender=" + sender
                + " ts=" + ts + " pdus=" + pdus.length
                + " sim=" + sim
                + " concat_parts=" + concatParts
                + " extras=" + extrasSummary(bundle)
                + " body=" + body);

        if (body.length() > 0) {
            deliver(ctx, sender, body.toString(), ts, sim);
        }

        ctx.sendBroadcast(new Intent(GatewayService.ACTION_SMS_CHANGED));
    }

    private static void deliver(Context ctx, String sender, String body,
                                long ts, int sim) {
        if (!Allowlist.matches(sender)) {
            AppLog.d("sender " + sender + " not in allowlist — local only");
        } else {
            GatewayService.ensureRunning(ctx);
            GatewayService.enqueueSmsIn(
                    sender, body.getBytes(UTF8), ts, sim);
        }
    }

    /**
     * Multi-SIM marking varies by Android version and ROM: `subscription`
     * is the official extra on API 22+; `slot`/`phone`/`sim_id`/`simSlot`
     * show up on older builds and OEM ROMs. Returns -1 when nothing marks
     * the receiving SIM (single-SIM, pre-API-22).
     */
    private static int simFromBundle(Bundle b) {
        String[] keys = {
                "subscription", "slot", "phone", "sim_id", "simId", "simSlot",
        };
        for (String k : keys) {
            Object v = b.get(k);
            if (v instanceof Number) return ((Number) v).intValue();
        }
        return -1;
    }

    /** First {@code max} bytes as lowercase hex, "…" marking truncation. */
    private static String hexHead(byte[] bytes, int max) {
        if (bytes == null) return "null";
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < bytes.length && i < max; i++) {
            sb.append(String.format("%02x", bytes[i]));
        }
        if (bytes.length > max) sb.append('…');
        return sb.toString();
    }

    /** Every extra except the binary PDUs — the discovery payload for
     * learning what a given handset/ROM actually reports. */
    private static String extrasSummary(Bundle b) {
        StringBuilder sb = new StringBuilder();
        for (String k : b.keySet()) {
            if ("pdus".equals(k)) continue;
            sb.append(k).append('=').append(b.get(k)).append(' ');
        }
        return sb.toString().trim();
    }
}
