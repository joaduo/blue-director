package com.bluesmart.recorder.audio

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioDeviceInfo
import com.bluesmart.recorder.log.EventLog

/**
 * Process-wide, ref-counted owner of the Bluetooth call link.
 *
 * Several features need the headset mic (the recorder service, with or
 * without "keep call mode", and STT sessions). Each one acquires the link
 * under its own holder name; the link closes only when the last holder
 * releases it, so one feature never closes it under another.
 *
 * Main thread only (like [BluetoothMicRoute]).
 */
@SuppressLint("StaticFieldLeak") // the route only holds the application context
object CallLink {

    private var route: BluetoothMicRoute? = null
    private val holders = mutableSetOf<String>()

    val state: BluetoothMicRoute.State
        get() = route?.state ?: BluetoothMicRoute.State.CLOSED

    /**
     * True while the link is open or coming up — the communication mode
     * is already ours while OPENING, so questions about who owns the mode
     * (the loop's mic-free guard, OutputUsage.resolve for spoken replies)
     * read this flag. Short sounds must instead check `state == OPEN`
     * like Earcons/BeepSynth do: call-channel audio written while the
     * route is still coming up can be dropped.
     */
    val active: Boolean
        get() = state != BluetoothMicRoute.State.CLOSED

    /**
     * Runs when the platform took the route away while at least one hold
     * still stands — the place to re-open it right away instead of waiting
     * for the next transition. Never fires on a requested [release].
     */
    var onLinkLost: (() -> Unit)? = null

    fun isHeldBy(holder: String) = holder in holders

    /**
     * Registers [holder] and opens the link for [input] if needed.
     * [onResult] runs on the main thread with true once the link is open.
     */
    fun acquire(context: Context, holder: String, input: AudioDeviceInfo, onResult: (Boolean) -> Unit) {
        val r = route(context)
        addHolder(holder)
        r.open(input, onResult)
    }

    /**
     * Registers [holder] without touching the route: adopts the link as it
     * stands (open under another holder, or to be opened later) when the
     * hold is wanted but there is no live input device to route it to.
     */
    fun retain(holder: String) {
        addHolder(holder)
    }

    /** Drops [holder]; closes the link when nobody holds it any more. */
    fun release(holder: String) {
        if (!holders.remove(holder)) return
        if (holders.isEmpty()) {
            route?.close()
        } else {
            EventLog.add(tag = EventLog.AUDIO, message = "call link kept open for ${holders.joinToString()}")
        }
    }

    private fun route(context: Context): BluetoothMicRoute =
        route ?: BluetoothMicRoute(context.applicationContext).also {
            route = it
            it.onRouteLost = { if (holders.isNotEmpty()) onLinkLost?.invoke() }
        }

    private fun addHolder(holder: String) {
        if (holders.add(holder) && holders.size > 1) {
            EventLog.add(tag = EventLog.AUDIO, message = "call link shared: ${holders.joinToString()}")
        }
    }
}
