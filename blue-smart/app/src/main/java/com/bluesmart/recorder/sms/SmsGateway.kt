package com.bluesmart.recorder.sms

import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import android.telephony.SmsManager
import com.bluesmart.recorder.log.EventLog

/**
 * The on-air leg: [SmsManager] multipart send to the server phone's
 * number. Receiving lives in [SmsReceiver]; per-part send results come
 * back as [ACTION_SENT] broadcasts to [SmsSentReceiver].
 *
 * [overrideSend] is the transport seam tests swap in — set it and the
 * real radio is never touched.
 */
object SmsGateway {

    const val ACTION_SENT_SUFFIX = ".SMS_SENT"
    const val EXTRA_ENTRY_ID = "entry_id"
    const val EXTRA_PARTS = "parts"

    fun actionSent(context: Context) = context.packageName + ACTION_SENT_SUFFIX

    @Volatile
    var overrideSend: ((dest: String, text: String) -> Boolean)? = null

    fun send(
        context: Context,
        entryId: Long,
        dest: String,
        text: String,
        subscriptionId: Int = SmsSim.DEFAULT_SUBSCRIPTION_ID,
    ) {
        val hook = overrideSend
        if (hook != null) {
            SmsHub.get(context).onSentResult(entryId, hook(dest, text), null, 1)
            return
        }
        val manager = smsManager(context, subscriptionId)
        val parts = manager.divideMessage(text)
        val action = actionSent(context)
        val sentIntents = parts.indices.map { index ->
            PendingIntent.getBroadcast(
                context,
                (entryId * 31 + index).toInt(),
                Intent(action)
                    .setPackage(context.packageName)
                    .putExtra(EXTRA_ENTRY_ID, entryId)
                    .putExtra(EXTRA_PARTS, parts.size),
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
        }
        if (parts.size == 1) {
            manager.sendTextMessage(dest, null, text, sentIntents[0], null)
        } else {
            manager.sendMultipartTextMessage(dest, null, parts, ArrayList(sentIntents), null)
        }
    }

    /**
     * The [SmsManager] for [subscriptionId] — a picked SIM sends through
     * its own subscription. An unset, stale or refused id falls back to
     * the default manager rather than failing the send.
     */
    private fun smsManager(context: Context, subscriptionId: Int): SmsManager {
        if (subscriptionId != SmsSim.DEFAULT_SUBSCRIPTION_ID) {
            try {
                val manager = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                    context.getSystemService(SmsManager::class.java)
                        .createForSubscriptionId(subscriptionId)
                } else {
                    @Suppress("DEPRECATION")
                    SmsManager.getSmsManagerForSubscriptionId(subscriptionId)
                }
                if (manager != null) return manager
            } catch (e: Exception) {
                EventLog.debug("sms: subscription $subscriptionId unavailable, default SIM sends (${e.message})")
            }
        }
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            context.getSystemService(SmsManager::class.java)
        } else {
            @Suppress("DEPRECATION")
            SmsManager.getDefault()
        }
    }
}
