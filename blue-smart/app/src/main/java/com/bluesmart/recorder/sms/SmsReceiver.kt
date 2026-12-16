package com.bluesmart.recorder.sms

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.provider.Telephony
import android.telephony.SmsMessage
import com.bluesmart.recorder.log.EventLog

/**
 * `SMS_RECEIVED` broadcast receiver, manifest-declared so replies arrive
 * with the app closed. Concatenated SMS are reassembled here (parts share
 * the same sender + concatenation reference) before anything reaches the
 * hub — one complete raw body per inbound message.
 */
class SmsReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Telephony.Sms.Intents.SMS_RECEIVED_ACTION) return
        val messages = Telephony.Sms.Intents.getMessagesFromIntent(intent) ?: return
        val pending = goAsync()
        Thread {
            try {
                for (msg in messages) deliver(context, msg)
            } finally {
                pending.finish()
            }
        }.start()
    }

    private fun deliver(context: Context, msg: SmsMessage) {
        val sender = msg.originatingAddress ?: return
        val body = msg.messageBody ?: return // binary/data SMS are not ours
        val concat = SmsPdu.concatInfo(msg.pdu, msg.userData)
        if (concat == null) {
            // PDU layout varies by stack (SMSC-prefixed vs bare TPDU) —
            // dump the head bytes so a reassembly miss can be diagnosed
            // from `adb logcat -s BlueSmart`.
            EventLog.debug(
                "sms: no concat header from $sender " +
                    "pdu=${hexHead(msg.pdu, 64)} ud=${hexHead(msg.userData, 16)}",
            )
        } else {
            EventLog.debug(
                "sms: part ${concat.seq}/${concat.total} ref=${concat.ref} " +
                    "from $sender (${body.length} chars)",
            )
        }
        // add() returns null while a multipart set is incomplete — that
        // must NOT fall through to `body` (a `?:` here would deliver every
        // part individually and then the joined body again).
        val complete = if (concat == null) {
            body
        } else {
            SmsReassembler.add(sender, concat.ref, concat.seq, concat.total, body)
        }
        if (complete != null) {
            EventLog.debug("sms: in from $sender (${complete.length} chars)")
            SmsHub.get(context).onIncomingSms(sender, complete, msg.timestampMillis)
        }
    }

    /** First [max] bytes as lowercase hex, `…` marking truncation. */
    private fun hexHead(bytes: ByteArray?, max: Int): String {
        if (bytes == null) return "null"
        val head = bytes.take(max).joinToString("") { "%02x".format(it) }
        return if (bytes.size > max) "$head…" else head
    }
}
