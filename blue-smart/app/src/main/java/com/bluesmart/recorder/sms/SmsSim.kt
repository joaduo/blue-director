package com.bluesmart.recorder.sms

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import android.telephony.SubscriptionInfo
import android.telephony.SubscriptionManager
import androidx.core.content.ContextCompat
import com.bluesmart.recorder.log.EventLog

/** One sendable subscription — a SIM the picker can offer. */
data class SimSubscription(
    val subscriptionId: Int,
    val label: String,
)

/**
 * Which SIM outbound SMS leaves on. The picker lives in SMS settings;
 * the send path only ever sees a subscription id —
 * [DEFAULT_SUBSCRIPTION_ID] means the platform default, exactly like
 * before dual-SIM support. Discovery needs READ_PHONE_STATE; without it
 * the picker hides and the default SIM sends.
 */
object SmsSim {

    /** Persisted "no pick": the platform default SIM sends. Same value as SubscriptionManager.INVALID_SUBSCRIPTION_ID. */
    const val DEFAULT_SUBSCRIPTION_ID = -1

    /**
     * The runtime permissions SIM discovery asks for — READ_PHONE_STATE
     * lists the subscriptions, READ_PHONE_NUMBERS lets their labels show
     * the line's own number.
     */
    val PERMISSIONS = arrayOf(
        Manifest.permission.READ_PHONE_STATE,
        Manifest.permission.READ_PHONE_NUMBERS,
    )

    fun hasPhoneState(context: Context): Boolean =
        ContextCompat.checkSelfPermission(context, Manifest.permission.READ_PHONE_STATE) ==
            PackageManager.PERMISSION_GRANTED

    /**
     * The active subscriptions, picker-labelled. Empty without
     * READ_PHONE_STATE or when the platform refuses the listing — the
     * caller then hides the picker and the default SIM sends. A refused
     * phone number only drops that SIM's number from its label.
     */
    fun activeSubscriptions(context: Context): List<SimSubscription> {
        if (!hasPhoneState(context)) return emptyList()
        val manager = context.getSystemService(SubscriptionManager::class.java)
            ?: return emptyList()
        val infos = try {
            manager.activeSubscriptionInfoList.orEmpty()
        } catch (e: Exception) {
            EventLog.debug("sms: subscription list unavailable: ${e.message}")
            return emptyList()
        }
        return infos.map { info ->
            SimSubscription(
                subscriptionId = info.subscriptionId,
                label = label(info.carrierName, phoneNumber(context, manager, info), info.simSlotIndex),
            )
        }
    }

    /**
     * The line's own number for a label — best effort. On API 33+
     * [SubscriptionManager.getPhoneNumber] throws SecurityException
     * without READ_PHONE_NUMBERS, READ_SMS or carrier privileges; a
     * refusal must not wipe the whole list, so it resolves to null and
     * [label] falls back to "Carrier · SIM n".
     */
    private fun phoneNumber(context: Context, manager: SubscriptionManager, info: SubscriptionInfo): String? =
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                if (ContextCompat.checkSelfPermission(context, Manifest.permission.READ_PHONE_NUMBERS) !=
                    PackageManager.PERMISSION_GRANTED
                ) {
                    return null
                }
                manager.getPhoneNumber(info.subscriptionId)
            } else {
                @Suppress("DEPRECATION")
                info.number
            }
        } catch (e: Exception) {
            EventLog.debug("sms: no phone number for subscription ${info.subscriptionId}: ${e.message}")
            null
        }

    /** "Carrier · number" / "Carrier · SIM n" / "SIM n" — pure so tests cover it. */
    fun label(carrier: CharSequence?, number: String?, slotIndex: Int): String {
        val carrierName = carrier?.toString()?.trim().orEmpty()
        val digits = number?.trim().orEmpty()
        val base = carrierName.ifEmpty { "SIM ${slotIndex + 1}" }
        return when {
            digits.isNotEmpty() -> "$base · $digits"
            carrierName.isNotEmpty() && slotIndex >= 0 -> "$base · SIM ${slotIndex + 1}"
            else -> base
        }
    }

    /**
     * The subscription id a send should use: [requested] only while it is
     * still one of the [active] ids — a SIM pulled since the pick (or a
     * send attempted without phone-state permission) resolves back to the
     * default.
     */
    fun resolve(requested: Int, active: List<Int>): Int =
        if (requested != DEFAULT_SUBSCRIPTION_ID && requested in active) requested
        else DEFAULT_SUBSCRIPTION_ID

    /**
     * A user pick of the sending SIM: persists [requested] resolved
     * against [active] (a stale id or "Default SIM" lands as the platform
     * default) and returns the effective subscription id.
     */
    fun select(prefs: SmsPrefs, requested: Int, active: List<Int>): Int {
        val resolved = resolve(requested, active)
        prefs.subscriptionId = resolved
        return resolved
    }
}
