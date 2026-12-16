package com.bluesmart.recorder.sms

import android.app.Activity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.telephony.SmsManager

/** Per-part send results of [SmsGateway.send] — lands even while the app is closed. */
class SmsSentReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        val id = intent.getLongExtra(SmsGateway.EXTRA_ENTRY_ID, -1L)
        if (id < 0) return
        val total = intent.getIntExtra(SmsGateway.EXTRA_PARTS, 1)
        SmsHub.get(context).onSentResult(
            id,
            resultCode == Activity.RESULT_OK,
            if (resultCode == Activity.RESULT_OK) null else errorName(resultCode),
            total,
        )
    }

    private fun errorName(code: Int): String = when (code) {
        SmsManager.RESULT_ERROR_GENERIC_FAILURE -> "generic failure"
        SmsManager.RESULT_ERROR_NO_SERVICE -> "no service"
        SmsManager.RESULT_ERROR_NULL_PDU -> "null PDU"
        SmsManager.RESULT_ERROR_RADIO_OFF -> "radio off"
        else -> "error $code"
    }
}
